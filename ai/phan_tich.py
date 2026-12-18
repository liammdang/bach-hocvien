"""
BACH · AI phân tích bài giảng
Chạy trên GitHub Actions (xem .github/workflows/ai-bai-giang.yml), không cần máy của ai bật.

Với mỗi buổi học có ai_status = 'cho' (Apps Script vừa thêm record, hoặc Bach bấm "Phân tích AI"):
  1. Tải video record từ Google Drive (file đã để "bất kỳ ai có đường liên kết")
  2. Gửi lên Gemini, nhờ ghi lại diễn biến buổi học theo mốc thời gian (lời giảng + chữ trên slide)
  3. Từ bản ghi đó, nhờ Gemini soạn ghi chú: tóm tắt, từ vựng, ngữ pháp, lỗi hay sai, bài tập, câu hỏi ôn tập
  4. Lưu vào Supabase (bảng hv_lesson_ai), đổi ai_status thành 'xong' để học viên thấy và hỏi AI

Biến môi trường: SUPABASE_URL, SUPABASE_SERVICE_KEY, GEMINI_API_KEY,
                 GEMINI_MODEL (tuỳ chọn, mặc định gemini-3.5-flash-lite), MAX_PER_RUN (tuỳ chọn, mặc định 4)
"""
import datetime, json, os, re, shutil, subprocess, sys, tempfile, time
import requests

SB = os.environ.get('SUPABASE_URL', '').rstrip('/')
SB_KEY = os.environ.get('SUPABASE_SERVICE_KEY', '')
GEM_KEY = os.environ.get('GEMINI_API_KEY', '')
MODEL = os.environ.get('GEMINI_MODEL') or 'gemini-3.5-flash-lite'
MAX_PER_RUN = int(os.environ.get('MAX_PER_RUN') or 4)
GEM = 'https://generativelanguage.googleapis.com'
HTTP = requests.Session()


# ---------------- Supabase ----------------
def sb(method, path, **kw):
    h = {'apikey': SB_KEY, 'Authorization': 'Bearer ' + SB_KEY, 'Content-Type': 'application/json'}
    h.update(kw.pop('headers', {}))
    r = HTTP.request(method, f'{SB}/rest/v1/{path}', headers=h, timeout=60, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f'Supabase {r.status_code}: {r.text[:300]}')
    return r.json() if r.text else None


def lessons_to_do():
    # 'dang' cũng lấy lại: workflow không chạy chồng nhau, nên 'dang' lúc bắt đầu nghĩa là lần trước bị ngắt giữa chừng
    return sb('GET', 'hv_lessons?select=id,title,kind,lesson_date,lesson_time,video_url,hv_classes(code,name,level,teacher)'
                     '&ai_status=in.(cho,dang)&video_url=not.is.null&order=lesson_date.desc,lesson_time.desc'
                     f'&limit={MAX_PER_RUN}')


def set_status(lid, status):
    sb('PATCH', f'hv_lessons?id=eq.{lid}', json={'ai_status': status}, headers={'Prefer': 'return=minimal'})


def save_ai(lid, **row):
    sb('POST', 'hv_lesson_ai?on_conflict=lesson_id', json={'lesson_id': lid, 'model': MODEL, 'updated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), **row},
       headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})


# ---------------- Google Drive ----------------
def drive_id(url):
    m = re.search(r'/d/([\w-]{10,})', url or '') or re.search(r'[?&]id=([\w-]{10,})', url or '')
    return m.group(1) if m else None


def download(fid, dest):
    url = f'https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t'
    with HTTP.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        if 'text/html' in r.headers.get('Content-Type', ''):
            raise RuntimeError('Drive không cho tải file này. Kiểm tra file đã để "Bất kỳ ai có đường liên kết – Người xem" chưa')
        with open(dest, 'wb') as f:
            for chunk in r.iter_content(8 << 20):
                f.write(chunk)
    size = os.path.getsize(dest)
    if size < 5_000_000:
        raise RuntimeError(f'File tải về quá nhỏ ({size} byte), có thể record bị lỗi')
    return size


# ---------------- Gemini ----------------
def gem_headers(extra=None):
    h = {'x-goog-api-key': GEM_KEY}
    h.update(extra or {})
    return h


def upload_to_gemini(path, mime, name):
    size = os.path.getsize(path)
    r = HTTP.post(f'{GEM}/upload/v1beta/files', timeout=60, headers=gem_headers({
        'X-Goog-Upload-Protocol': 'resumable', 'X-Goog-Upload-Command': 'start',
        'X-Goog-Upload-Header-Content-Length': str(size), 'X-Goog-Upload-Header-Content-Type': mime,
        'Content-Type': 'application/json'}), json={'file': {'display_name': name}})
    r.raise_for_status()
    up = r.headers['x-goog-upload-url']
    with open(path, 'rb') as f:
        r = HTTP.post(up, data=f, timeout=1800, headers={
            'Content-Length': str(size), 'X-Goog-Upload-Offset': '0', 'X-Goog-Upload-Command': 'upload, finalize'})
    r.raise_for_status()
    file = r.json()['file']
    for _ in range(120):                      # đợi Gemini xử lý video, tối đa 20 phút
        if file.get('state') == 'ACTIVE':
            return file
        if file.get('state') == 'FAILED':
            raise RuntimeError('Gemini không xử lý được video này')
        time.sleep(10)
        file = HTTP.get(f'{GEM}/v1beta/{file["name"]}', headers=gem_headers(), timeout=60).json()
    raise RuntimeError('Gemini xử lý video quá lâu')


def delete_gemini_file(file):
    try:
        HTTP.delete(f'{GEM}/v1beta/{file["name"]}', headers=gem_headers(), timeout=60)
    except Exception:
        pass


def generate(parts, config=None, system=None):
    body = {'contents': [{'role': 'user', 'parts': parts}], 'generationConfig': {'maxOutputTokens': 65536, **(config or {})}}
    if system:
        body['systemInstruction'] = {'parts': [{'text': system}]}
    for attempt in range(4):
        r = HTTP.post(f'{GEM}/v1beta/models/{MODEL}:generateContent', headers=gem_headers(), json=body, timeout=1800)
        if r.status_code in (429, 500, 503) and attempt < 3:
            time.sleep(30 * (attempt + 1))
            continue
        if r.status_code >= 300:
            raise RuntimeError(f'Gemini {r.status_code}: {r.text[:400]}')
        data = r.json()
        cand = (data.get('candidates') or [{}])[0]
        text = ''.join(p.get('text', '') for p in cand.get('content', {}).get('parts', []) if not p.get('thought'))
        if not text.strip():
            raise RuntimeError(f'Gemini không trả lời (finishReason={cand.get("finishReason")})')
        return text, (data.get('usageMetadata') or {}).get('totalTokenCount', 0)
    raise RuntimeError('Gemini bận, sẽ thử lại lần sau')


def lesson_context(l):
    c = l.get('hv_classes') or {}
    return (f'Lớp {c.get("code", "")} ({c.get("name", "")}), trình độ {c.get("level", "")}, {c.get("teacher", "")}. '
            f'Buổi "{l["title"]}" ngày {l["lesson_date"]} lúc {l.get("lesson_time") or ""}.')


TRANSCRIPT_PROMPT = """Đây là record một buổi học tiếng Đức online của trung tâm Bach Institut. {ctx}
Giáo viên giảng bằng tiếng Việt, xen nhiều tiếng Đức.

Hãy ghi lại diễn biến buổi học theo mốc thời gian, mỗi đoạn bắt đầu bằng [mm:ss] hoặc [h:mm:ss]:
- Ghi lại ý giảng chính của giáo viên bằng tiếng Việt, đủ để người vắng buổi hiểu được bài (bỏ chữ đệm, chuyện ngoài lề).
- Giữ nguyên mọi từ, câu, ví dụ tiếng Đức, viết đúng chính tả và mạo từ.
- Khi màn hình chia sẻ slide, sách hoặc bảng, chép lại chữ quan trọng trên đó: [MÀN HÌNH: ...]
- Ghi câu hỏi của học viên, lỗi học viên mắc và cách giáo viên sửa.
- Ghi bài tập về nhà nếu giáo viên giao.
- Không ghi họ tên, số điện thoại hay chuyện riêng của học viên: gọi chung là "học viên".
Chỉ trả về bản ghi, không viết lời mở đầu."""

NOTES_PROMPT = """Dưới đây là bản ghi một buổi học tiếng Đức ở Bach Institut. {ctx}
Soạn ghi chú cho học viên ôn lại buổi này, bằng tiếng Việt thân thiện, dễ hiểu. Chỉ dùng nội dung có trong buổi học, không thêm kiến thức mà buổi học không dạy.
- tom_tat: 3–5 câu, buổi này học gì, học xong làm được gì
- noi_dung: các phần chính theo thứ tự, mỗi phần có mốc giờ bắt đầu (mm:ss) để học viên tua video
- tu_vung: từ mới quan trọng của buổi (danh từ kèm der/die/das và số nhiều nếu có), nghĩa tiếng Việt, 1 ví dụ
- ngu_phap: điểm ngữ pháp được giảng, giải thích ngắn, ví dụ tiếng Đức kèm nghĩa
- loi_hay_sai: lỗi học viên mắc trong buổi và cách nói đúng (để trống nếu không có)
- bai_tap_ve_nha: bài tập giáo viên giao, để trống nếu không có
- cau_hoi_on_tap: 4–6 câu hỏi để học viên tự kiểm tra, kèm đáp án
- goi_y_hoi: 3–4 câu ngắn học viên có thể hỏi trợ giảng AI về buổi này

BẢN GHI:
{transcript}"""

NOTES_SCHEMA = {
    'type': 'OBJECT',
    'properties': {
        'tom_tat': {'type': 'STRING'},
        'noi_dung': {'type': 'ARRAY', 'items': {'type': 'OBJECT', 'properties': {
            'moc': {'type': 'STRING'}, 'tieu_de': {'type': 'STRING'}, 'chi_tiet': {'type': 'STRING'}}, 'required': ['moc', 'tieu_de']}},
        'tu_vung': {'type': 'ARRAY', 'items': {'type': 'OBJECT', 'properties': {
            'tu': {'type': 'STRING'}, 'nghia': {'type': 'STRING'}, 'vi_du': {'type': 'STRING'}}, 'required': ['tu', 'nghia']}},
        'ngu_phap': {'type': 'ARRAY', 'items': {'type': 'OBJECT', 'properties': {
            'chu_de': {'type': 'STRING'}, 'giai_thich': {'type': 'STRING'},
            'vi_du': {'type': 'ARRAY', 'items': {'type': 'STRING'}}}, 'required': ['chu_de', 'giai_thich']}},
        'loi_hay_sai': {'type': 'ARRAY', 'items': {'type': 'OBJECT', 'properties': {
            'sai': {'type': 'STRING'}, 'dung': {'type': 'STRING'}, 'giai_thich': {'type': 'STRING'}}, 'required': ['sai', 'dung']}},
        'bai_tap_ve_nha': {'type': 'STRING'},
        'cau_hoi_on_tap': {'type': 'ARRAY', 'items': {'type': 'OBJECT', 'properties': {
            'hoi': {'type': 'STRING'}, 'dap_an': {'type': 'STRING'}}, 'required': ['hoi', 'dap_an']}},
        'goi_y_hoi': {'type': 'ARRAY', 'items': {'type': 'STRING'}},
    },
    'required': ['tom_tat', 'noi_dung', 'tu_vung', 'ngu_phap', 'cau_hoi_on_tap', 'goi_y_hoi'],
}


def transcribe(video_path, ctx, work):
    """Gửi video (độ phân giải thấp: đủ đọc slide, rẻ hơn). Video quá dài thì gửi riêng phần tiếng."""
    prompt = TRANSCRIPT_PROMPT.format(ctx=ctx)
    file = upload_to_gemini(video_path, 'video/mp4', os.path.basename(video_path))
    try:
        return generate([{'file_data': {'mime_type': file.get('mimeType', 'video/mp4'), 'file_uri': file['uri']}}, {'text': prompt}],
                        {'mediaResolution': 'MEDIA_RESOLUTION_LOW'})
    except RuntimeError as e:
        if not re.search(r'too (long|large)|exceeds|token', str(e), re.I) or not shutil.which('ffmpeg'):
            raise
        print('  video quá dài cho một lần, chuyển sang chỉ gửi phần tiếng')
    finally:
        delete_gemini_file(file)
    audio = os.path.join(work, 'audio.mp3')
    subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-i', video_path, '-vn', '-ac', '1', '-b:a', '48k', audio], check=True)
    file = upload_to_gemini(audio, 'audio/mpeg', 'audio.mp3')
    try:
        return generate([{'file_data': {'mime_type': 'audio/mpeg', 'file_uri': file['uri']}},
                         {'text': prompt + '\n(Chỉ có phần tiếng, không có hình: bỏ qua yêu cầu chép chữ trên màn hình.)'}])
    finally:
        delete_gemini_file(file)


def analyse(l):
    fid = drive_id(l['video_url'])
    if not fid:
        raise RuntimeError('Link record không phải link file Google Drive')
    ctx = lesson_context(l)
    work = tempfile.mkdtemp()
    try:
        video = os.path.join(work, 'video.mp4')
        print(f'  tải video: {download(fid, video) / 1e6:.0f} MB')
        transcript, t1 = transcribe(video, ctx, work)
        print(f'  bản ghi: {len(transcript)} ký tự')
        raw, t2 = generate([{'text': NOTES_PROMPT.format(ctx=ctx, transcript=transcript)}],
                           {'responseMimeType': 'application/json', 'responseSchema': NOTES_SCHEMA})
        notes = json.loads(raw)
        return notes, transcript, t1 + t2
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    missing = [k for k, v in {'SUPABASE_URL': SB, 'SUPABASE_SERVICE_KEY': SB_KEY, 'GEMINI_API_KEY': GEM_KEY}.items() if not v]
    if missing:
        sys.exit('Thiếu secret: ' + ', '.join(missing))
    todo = lessons_to_do()
    print(f'{len(todo)} buổi cần phân tích (model {MODEL})')
    failed = 0
    for l in todo:
        print(f'- {(l.get("hv_classes") or {}).get("code")} · {l["lesson_date"]} · {l["title"]}')
        set_status(l['id'], 'dang')
        try:
            notes, transcript, tokens = analyse(l)
            save_ai(l['id'], notes=notes, transcript=transcript, error=None, tokens=tokens)
            set_status(l['id'], 'xong')
            print(f'  xong, {tokens} token')
        except Exception as e:
            failed += 1
            msg = str(e)[:500]
            print('  LỖI:', msg)
            save_ai(l['id'], error=msg)
            set_status(l['id'], 'loi')
    if failed:
        sys.exit(f'{failed} buổi bị lỗi, xem log ở trên')


if __name__ == '__main__':
    main()

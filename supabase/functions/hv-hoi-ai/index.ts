// BACH · Hỏi AI về một buổi học
// Supabase Edge Function "hv-hoi-ai". Web gọi hàm này với phiên đăng nhập của học viên.
// Hàm chỉ trả lời về buổi học mà học viên đó được xem (kiểm tra bằng chính quyền của học viên),
// dựa trên ghi chú và bản ghi do AI soạn sau buổi học.
// Secrets cần đặt: GEMINI_API_KEY. Tuỳ chọn: GEMINI_CHAT_MODEL (mặc định gemini-3.5-flash-lite), AI_DAILY_LIMIT (mặc định 30)
import { createClient } from 'npm:@supabase/supabase-js@2';

const MODEL = Deno.env.get('GEMINI_CHAT_MODEL') || 'gemini-3.5-flash-lite';
const LIMIT = Number(Deno.env.get('AI_DAILY_LIMIT') || 30);
const cors = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Headers': 'authorization, x-client-info, apikey, content-type',
  'Access-Control-Allow-Methods': 'POST, OPTIONS',
};
const reply = (status: number, body: Record<string, unknown>) =>
  new Response(JSON.stringify(body), { status, headers: { ...cors, 'Content-Type': 'application/json' } });

const SYSTEM = `Bạn là trợ giảng tiếng Đức của trung tâm Bach Institut, đang giúp một học viên ôn lại một buổi học cụ thể.
- Trả lời bằng tiếng Việt, thân thiện, ngắn gọn, dễ hiểu với người mới học. Ví dụ tiếng Đức luôn kèm nghĩa tiếng Việt.
- Dựa vào ghi chú và bản ghi buổi học được cung cấp. Khi phần đó có trong video, chỉ mốc giờ để học viên tua lại, ví dụ (xem đoạn 23:40).
- Câu hỏi về tiếng Đức nhưng buổi này không dạy: vẫn trả lời, và nói rõ là phần này ngoài nội dung buổi học.
- Không bịa ra điều giáo viên đã nói. Không chắc thì nói không chắc và gợi ý hỏi lại giáo viên.
- Học viên nhờ làm bài tập về nhà: hướng dẫn cách làm và cho ví dụ tương tự, không đưa đáp án làm sẵn cho cả bài.
- Câu hỏi không liên quan đến việc học tiếng Đức: từ chối nhẹ nhàng trong một câu.
- Định dạng: đoạn ngắn, gạch đầu dòng bằng "- ", in đậm bằng **...**. Không dùng bảng, không dùng tiêu đề.`;

Deno.serve(async (req) => {
  if (req.method === 'OPTIONS') return new Response('ok', { headers: cors });
  if (req.method !== 'POST') return reply(405, { error: 'Chỉ nhận POST' });
  try {
    const url = Deno.env.get('SUPABASE_URL')!;
    const authHeader = req.headers.get('Authorization') || '';
    const { lesson_id, question } = await req.json().catch(() => ({}));
    const q = String(question || '').trim();
    if (!lesson_id || !q) return reply(400, { error: 'Thiếu câu hỏi' });
    if (q.length > 1000) return reply(400, { error: 'Câu hỏi dài quá, bạn viết ngắn lại dưới 1000 ký tự nha' });

    // Quyền của chính học viên: chỉ đọc được buổi học của lớp mình
    const asUser = createClient(url, Deno.env.get('SUPABASE_ANON_KEY')!, { global: { headers: { Authorization: authHeader } } });
    const { data: { user } } = await asUser.auth.getUser();
    if (!user) return reply(401, { error: 'Bạn cần đăng nhập lại' });
    const { data: lesson } = await asUser.from('hv_lessons')
      .select('id,title,lesson_date,hv_classes(code,name,level)').eq('id', lesson_id).maybeSingle();
    if (!lesson) return reply(403, { error: 'Bạn không xem được buổi học này' });
    const { data: ai } = await asUser.from('hv_lesson_ai').select('notes,transcript').eq('lesson_id', lesson_id).maybeSingle();
    if (!ai?.notes) return reply(409, { error: 'Buổi này chưa có ghi chú AI, bạn quay lại sau nha' });

    const admin = createClient(url, Deno.env.get('SUPABASE_SERVICE_ROLE_KEY')!);
    const startVN = new Date(Date.now() + 7 * 3600e3); startVN.setUTCHours(0, 0, 0, 0);
    const since = new Date(startVN.getTime() - 7 * 3600e3).toISOString();
    const { count } = await admin.from('hv_ai_chat').select('id', { count: 'exact', head: true })
      .eq('user_id', user.id).gte('created_at', since);
    if ((count ?? 0) >= LIMIT) return reply(429, { error: `Hôm nay bạn đã hỏi đủ ${LIMIT} câu. Mai hỏi tiếp, hoặc nhắn giáo viên nha` });

    const { data: past } = await admin.from('hv_ai_chat').select('question,answer')
      .eq('user_id', user.id).eq('lesson_id', lesson_id).not('answer', 'is', null)
      .order('created_at', { ascending: false }).limit(6);

    const c = (lesson as any).hv_classes || {};
    const context = `BUỔI HỌC: lớp ${c.code} (${c.name}), trình độ ${c.level}. "${lesson.title}", ngày ${lesson.lesson_date}.

GHI CHÚ BUỔI HỌC (JSON):
${JSON.stringify(ai.notes)}

BẢN GHI BUỔI HỌC THEO MỐC GIỜ:
${String(ai.transcript || '').slice(0, 400000)}`;
    const contents = [
      { role: 'user', parts: [{ text: context }] },
      { role: 'model', parts: [{ text: 'Mình đã đọc xong nội dung buổi học. Bạn cứ hỏi nha.' }] },
      ...(past || []).reverse().flatMap((p) => [
        { role: 'user', parts: [{ text: p.question }] },
        { role: 'model', parts: [{ text: p.answer }] },
      ]),
      { role: 'user', parts: [{ text: q }] },
    ];
    const r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${MODEL}:generateContent`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'x-goog-api-key': Deno.env.get('GEMINI_API_KEY')! },
      body: JSON.stringify({ systemInstruction: { parts: [{ text: SYSTEM }] }, contents, generationConfig: { maxOutputTokens: 2048 } }),
    });
    if (!r.ok) {
      console.error('Gemini', r.status, (await r.text()).slice(0, 500));
      return reply(502, { error: 'AI đang bận, bạn thử lại sau ít phút nha' });
    }
    const data = await r.json();
    const answer = (data.candidates?.[0]?.content?.parts || [])
      .filter((p: any) => !p.thought).map((p: any) => p.text || '').join('').trim();
    if (!answer) return reply(502, { error: 'AI chưa trả lời được câu này, bạn hỏi lại theo cách khác nha' });

    await admin.from('hv_ai_chat').insert({ user_id: user.id, lesson_id, question: q, answer });
    return reply(200, { answer, remaining: Math.max(0, LIMIT - (count ?? 0) - 1) });
  } catch (e) {
    console.error(e);
    return reply(500, { error: 'Có lỗi, bạn thử lại sau nha' });
  }
});

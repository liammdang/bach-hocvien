# Bach · Trang học viên (hocvien.bachinstitut.vn)

- `web/index.html`: toàn bộ trang web. Điền `SUPABASE_URL` và `SUPABASE_ANON_KEY` ở đầu phần script.
- `netlify.toml`: Netlify đưa thư mục `web/` lên mạng, chặn Google index.
- `.github/workflows/ai-bai-giang.yml` + `ai/phan_tich.py`: cứ 30 phút, Gemini phân tích record buổi học mới.
- `supabase/functions/hv-hoi-ai/index.ts`: hàm "Hỏi AI", dán vào Supabase Edge Functions.

Không đưa lên repo này: các file SQL có mật khẩu (2-du-lieu-bach.sql, 4-tu-dong-record.sql), file Excel tài khoản, tu-dong-record.gs.

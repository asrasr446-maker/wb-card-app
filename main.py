import os
import io
import json
import hmac
import hashlib
import base64
import uuid
import asyncio
import logging
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager

import httpx
import aiosqlite
from PIL import Image
from rembg import remove, new_session
from fastapi.middleware.cors import CORSMiddleware
from aiogram import Bot, Dispatcher, types
from aiogram.filters import CommandStart
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GPTUNNEL_API_KEY = os.getenv("GPTUNNEL_API_KEY", "")
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://github.io")
SERVER_URL = os.getenv("SERVER_URL", "https://example.com")

DB_PATH = "users.db"

TARIFFS = {
    "start": {"name": "Старт (15 кредитов)", "credits": 15, "price": "290.00"},
    "seller": {"name": "Селлер (50 кредитов)", "credits": 50, "price": "690.00"},
    "business": {"name": "Бизнес (150 кредитов)", "credits": 150, "price": "1490.00"},
}

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                credits INTEGER DEFAULT 2
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                payment_id TEXT PRIMARY KEY,
                user_id INTEGER,
                credits INTEGER,
                status TEXT
            )
        """)
        await db.commit()

async def get_or_create_user(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        if row is None:
            await db.execute("INSERT INTO users (user_id, credits) VALUES (?, 2)", (user_id,))
            await db.commit()
            return 2
        return row[0]

async def update_credits(user_id: int, delta: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET credits = credits + ? WHERE user_id = ?", (delta, user_id))
        await db.commit()
        cursor = await db.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return row[0] if row else 0

def validate_telegram_data(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Нет данных авторизации Telegram")
    parsed_data = dict(parse_qsl(init_data))
    received_hash = parsed_data.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Отсутствует подпись hash")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if calculated_hash != received_hash:
        raise HTTPException(status_code=403, detail="Неверная подпись Telegram")
    return json.loads(parsed_data.get("user", "{}"))

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await get_or_create_user(message.from_user.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎨 Создать карточку товара", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])
    await message.answer(
        "👋 Привет! Я помогу создать продающую карточку для Wildberries и Ozon за 1 минуту.\n\n"
        "🎁 Вам начислено **2 бесплатных кредита** на генерацию фонов.\n"
        "✂️ Удаление фона и редактор текста — **бесплатно**!",
        reply_markup=kb,
        parse_mode="Markdown"
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    polling_task = asyncio.create_task(dp.start_polling(bot))
    yield
    polling_task.cancel()
    await bot.session.close()

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.post("/api/user")
async def api_get_user(request: Request):
    body = await request.json()
    user = validate_telegram_data(body.get("initData", ""))
    credits = await get_or_create_user(user["id"])
    return {"user_id": user["id"], "credits": credits}

@app.post("/api/remove-bg")
async def api_remove_bg(initData: str = Form(...), file: UploadFile = File(...)):
    user = validate_telegram_data(initData)
    await get_or_create_user(user["id"])
    image_bytes = await file.read()
    input_image = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    input_image.thumbnail((1200, 1200))
    session = new_session("isnet-general-use")
    output_image = remove(input_image, session=session)


    buf = io.BytesIO()
    output_image.save(buf, format="PNG")
    b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")
    return {"image": f"data:image/png;base64,{b64_img}"}

@app.post("/api/generate")
async def api_generate(request: Request):
    body = await request.json()
    user = validate_telegram_data(body.get("initData", ""))
    user_id = user["id"]
    prompt = body.get("prompt", "Чистый минималистичный подиум, студийный свет")
    credits = await get_or_create_user(user_id)
    if credits < 1:
        raise HTTPException(status_code=402, detail="Недостаточно кредитов. Пополните баланс.")
    full_prompt = (
        f"Advertising product photography background for marketplace card, {prompt}. "
        "Empty center space for placing a product, studio lighting, high quality, 8k, no text."
    )
    headers = {
        "Authorization": f"Bearer {GPTUNNEL_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "dall-e-3",
        "prompt": full_prompt,
        "n": 1,
        "size": "1024x1792",
        "response_format": "b64_json"
    }
    async with httpx.AsyncClient(timeout=90.0) as client:
        resp = await client.post("https://gptunnel.ru/v1/images/generations", json=payload, headers=headers)
        if resp.status_code != 200:
            logging.error(f"GPTunnel error: {resp.text}")
            raise HTTPException(status_code=500, detail="Ошибка генерации нейросети. Попробуйте позже.")
        data = resp.json()
        b64_bg = data["data"][0]["b64_json"]
    new_credits = await update_credits(user_id, -1)
    return {"image": f"data:image/png;base64,{b64_bg}", "credits": new_credits}

@app.post("/api/create-payment")
async def api_create_payment(request: Request):
    body = await request.json()
    user = validate_telegram_data(body.get("initData", ""))
    tariff_key = body.get("tariff")
    if tariff_key not in TARIFFS:
        raise HTTPException(status_code=400, detail="Неверный тариф")
    tariff = TARIFFS[tariff_key]
    idempotence_key = str(uuid.uuid4())
    payment_payload = {
        "amount": {"value": tariff["price"], "currency": "RUB"},
        "confirmation": {"type": "redirect", "return_url": WEBAPP_URL},
        "capture": True,
        "description": f"Пополнение баланса: {tariff['name']}",
        "metadata": {"user_id": user["id"], "credits": tariff["credits"]}
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.yookassa.ru/v3/payments",
            json=payment_payload,
            auth=(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
            headers={"Idempotence-Key": idempotence_key}
        )
        if resp.status_code != 200:
            logging.error(f"YooKassa error: {resp.text}")
            raise HTTPException(status_code=500, detail="Ошибка создания платежа ЮKassa")
        pay_data = resp.json()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO payments (payment_id, user_id, credits, status) VALUES (?, ?, ?, ?)",
            (pay_data["id"], user["id"], tariff["credits"], "pending")
        )
        await db.commit()
    return {"confirmation_url": pay_data["confirmation"]["confirmation_url"]}

@app.post("/api/yookassa-webhook")
async def yookassa_webhook(request: Request):
    event = await request.json()
    if event.get("event") == "payment.succeeded":
        pay_obj = event.get("object", {})
        payment_id = pay_obj.get("id")
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT user_id, credits, status FROM payments WHERE payment_id = ?",
                (payment_id,)
            )
            row = await cursor.fetchone()
            if row and row[2] != "succeeded":
                user_id, credits, _ = row
                await db.execute("UPDATE payments SET status = 'succeeded' WHERE payment_id = ?", (payment_id,))
                await db.execute("UPDATE users SET credits = credits + ? WHERE user_id = ?", (credits, user_id))
                await db.commit()
                try:
                    await bot.send_message(user_id, f"✅ Оплата прошла успешно! Начислено кредитов: **+{credits}**", parse_mode="Markdown")
                except Exception:
                    pass
    return {"status": "ok"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", 8000)))

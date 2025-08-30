# qr_login.py
import asyncio, os
from pathlib import Path
from telethon import TelegramClient
from telethon.errors.rpcerrorlist import PhoneNumberBannedError
import qrcode

API_ID   = 21011183
API_HASH = "a0b66e6fd9dd5119d87c405e6f83a9e7"   # من my.telegram.org
SESSION  = "tg_signal_session"                  # سيُنشىء tg_signal_session.session

# مسار الصورة على سطح المكتب
DESKTOP_PNG = str(Path.home() / "Desktop" / "tg_login_qr.png")

async def main():
    client = TelegramClient(SESSION, API_ID, API_HASH)
    await client.connect()

    # لو الجلسة موجودة أصلاً، خلّص
    if await client.is_user_authorized():
        print("✅ الجلسة موجودة مسبقًا:", f"{SESSION}.session")
        await client.disconnect()
        return

    print("🔳 افتح تيليغرام بالموبايل > الإعدادات > الأجهزة > ربط جهاز (Scan QR)")
    try:
        qr = await client.qr_login()
    except PhoneNumberBannedError:
        print("❌ الرقم مرفوض لتسجيل دخول API حتى عبر QR.")
        await client.disconnect()
        return

    while True:
        try:
            # أنشئ صورة QR واحفظها على سطح المكتب
            img = qrcode.make(qr.url)
            img.save(DESKTOP_PNG)

            print(f"⬛ تم إنشاء: {DESKTOP_PNG}")
            print("⏳ بستنّى المسح والموافقة من الهاتف... (Settings > Devices > Link Desktop Device)")

            # افتح الصورة تلقائيًا على ويندوز
            try:
                os.startfile(DESKTOP_PNG)
            except Exception:
                pass  # افتحها يدويًا إذا ما اشتغلت

            # انتظر المسح/الموافقة
            await qr.wait()
            break  # نجح المسح
        except Exception:
            # انتهت صلاحية QR → أعِد إنشاءه
            await qr.recreate()
            print("🔄 تم تحديث الـ QR — أعد مسح الصورة الجديدة خلال دقيقة.")
            await asyncio.sleep(1.0)

    print("✅ تم تسجيل الدخول وحفظ الجلسة:", f"{SESSION}.session")
    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())

import asyncio

from uni_news_bot import load_settings, send_telegram_message


async def main() -> None:
    await send_telegram_message(
        load_settings(),
        "مرحبا، تم تفعيل بوت إعلانات الجامعة. ستصلك الإعلانات والتنبيهات هنا.",
    )


asyncio.run(main())

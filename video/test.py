import yaml
import asyncio
from pyrogram import Client

# 加载配置
with open("config.yaml", "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

async def main():
    # 建立一个全新的测试 Session
    app = Client(
        "ice_breaker",
        api_id=config['telegram']['api_id'],
        api_hash=config['telegram']['api_hash'],
        bot_token=config['telegram']['bot_token'],
        proxy={"scheme": "socks5", "hostname": "127.0.0.1", "port": 7890}
    )

    async with app:
        print(f"正在通过用户名 @daily_ani 强行连接...")
        try:
            # 1. 尝试获取频道信息（这一步会强行刷新 access_hash）
            chat = await app.get_chat("@daily_ani")
            print(f"✅ 成功找到频道: {chat.title} (ID: {chat.id})")
            
            # 2. 发送一条测试消息
            await app.send_message("@daily_ani", "🚀 频道用户名激活成功！自动化流水线已就绪。")
            print("🎉 消息发送成功！现在你的机器人已经彻底‘记住’这个频道了。")
            
        except Exception as e:
            print(f"❌ 还是不行，原因: {e}")
            print("\n请确认：机器人 DailyAni_bot 已经在频道管理员列表里，并开启了‘发布消息’权限。")

if __name__ == "__main__":
    asyncio.run(main())
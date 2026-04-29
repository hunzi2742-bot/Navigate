from fastapi import FastAPI, Request, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Boolean, func
from sqlalchemy.orm import sessionmaker, Session, declarative_base
import hashlib, os, secrets, hmac, json, base64

# ── Region Config ──
# "domestic" = 国内环境, "overseas" = 海外环境
REGION = os.environ.get("REGION", "overseas")

# ── Database ──
engine = create_engine("sqlite:///nav.db", connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

class User(Base):
    """管理员用户表"""
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    username = Column(String(50), unique=True, nullable=False, comment="管理员用户名")
    password = Column(String(128), nullable=False, comment="密码(MD5加密)")
    is_enabled = Column(Boolean, default=True, comment="账号是否启用")

class Category(Base):
    """侧边栏分类表，按 sort_order 升序排列"""
    __tablename__ = "categories"
    id = Column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    name = Column(String(100), nullable=False, comment="分类名称")
    sort_order = Column(Integer, default=0, comment="排序权重，升序排列")
    is_enabled = Column(Boolean, default=True, comment="是否启用显示")

class Link(Base):
    """导航链接内容表"""
    __tablename__ = "links"
    id = Column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    cat_id = Column(Integer, nullable=False, comment="所属分类ID")
    title = Column(String(200), nullable=False, comment="链接标题")
    url = Column(String(500), nullable=False, comment="链接地址")
    desc = Column(String(300), default="", comment="简短描述")
    icon = Column(String(500), default="", comment="图标URL")
    detail = Column(String(1000), default="", comment="详细功能介绍(鼠标悬停展示)")
    is_enabled = Column(Boolean, default=True, comment="是否启用显示")

class Banner(Base):
    """顶部轮播广告表，支持档期控制与默认广告补位"""
    __tablename__ = "banners"
    id = Column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    img_url = Column(String(500), nullable=False, comment="广告图片URL")
    link_url = Column(String(500), default="", comment="点击跳转地址")
    sort = Column(Integer, default=0, comment="排序权重，升序排列")
    is_enabled = Column(Boolean, default=True, comment="手动总开关")
    is_default = Column(Boolean, default=False, comment="是否为默认广告(正式广告不足时补位)")
    start_time = Column(DateTime, nullable=True, comment="档期开始时间(为空则不限制)")
    end_time = Column(DateTime, nullable=True, comment="档期结束时间(为空则不限制)")

class VisitLog(Base):
    """流量统计表，记录每个IP的访问次数及最后访问时间"""
    __tablename__ = "visit_logs"
    id = Column(Integer, primary_key=True, autoincrement=True, comment="主键ID")
    ip = Column(String(50), unique=True, nullable=False, comment="访客IP地址")
    visit_count = Column(Integer, default=1, comment="累计访问次数")
    last_visit = Column(DateTime, default=lambda: datetime.now(timezone.utc), comment="最后访问时间")
    is_enabled = Column(Boolean, default=True, comment="记录是否有效")

# 创建表 & 迁移旧表结构
Base.metadata.create_all(bind=engine)

# ── Schema Migration: banners.expire_at → start_time + end_time ──
def migrate_banners():
    import sqlite3
    conn = sqlite3.connect("nav.db")
    cols = [row[1] for row in conn.execute("PRAGMA table_info(banners)").fetchall()]
    if "expire_at" in cols and "start_time" not in cols:
        conn.execute("ALTER TABLE banners ADD COLUMN start_time TEXT")
        conn.execute("ALTER TABLE banners ADD COLUMN end_time TEXT")
        conn.execute("UPDATE banners SET end_time = expire_at WHERE expire_at IS NOT NULL")
        conn.execute("""
            CREATE TABLE banners_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                img_url VARCHAR(500) NOT NULL,
                link_url VARCHAR(500),
                sort INTEGER,
                is_enabled BOOLEAN,
                is_default BOOLEAN,
                start_time DATETIME,
                end_time DATETIME
            )
        """)
        conn.execute("""INSERT INTO banners_new (id, img_url, link_url, sort, is_enabled, is_default, start_time, end_time)
                        SELECT id, img_url, link_url, sort, is_enabled, is_default, start_time, end_time FROM banners""")
        conn.execute("DROP TABLE banners")
        conn.execute("ALTER TABLE banners_new RENAME TO banners")
        conn.commit()
    conn.close()

migrate_banners()

# ── Fix existing default banners with empty link_url ──
def fix_empty_banner_links():
    import sqlite3
    conn = sqlite3.connect("nav.db")
    defaults = [
        (1, "https://www.apple.com"),
        (2, "https://www.microsoft.com"),
        (3, "https://github.com"),
        (4, "https://www.google.com"),
        (5, "https://www.amazon.com"),
    ]
    for sort_val, url in defaults:
        conn.execute(
            "UPDATE banners SET link_url = ? WHERE is_default = 1 AND sort = ? AND (link_url IS NULL OR link_url = '')",
            (url, sort_val)
        )
    conn.commit()
    conn.close()

fix_empty_banner_links()

# ── Helpers ──
def md5(s): return hashlib.md5(s.encode()).hexdigest()

JWT_SECRET = os.environ.get("JWT_SECRET", secrets.token_hex(32))
JWT_EXP_HOURS = 24

def jwt_encode(payload: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    sig = hmac.new(JWT_SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"{header}.{body}.{sig}"

def jwt_decode(token: str) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("bad token")
    header, body, sig = parts
    expected = hmac.new(JWT_SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("bad signature")
    payload = json.loads(base64.urlsafe_b64decode(body + "=="))
    if payload.get("exp", 0) < datetime.now(timezone.utc).timestamp():
        raise ValueError("expired")
    return payload

# ── Captcha Store (in-memory) ──
captcha_store: dict[str, str] = {}

def gen_captcha_id():
    return secrets.token_urlsafe(16)

# ── Seed Data ──

# 公共 Banner 数据（5张，满足 Swiper 3D loop 最小 DOM 数量）
SEED_BANNERS = [
    Banner(img_url="https://picsum.photos/seed/nav-banner1/1200/350", link_url="https://www.apple.com", sort=1,
           is_default=True, start_time=None, end_time=None),
    Banner(img_url="https://picsum.photos/seed/nav-banner2/1200/350", link_url="https://www.microsoft.com", sort=2,
           is_default=True, start_time=None, end_time=None),
    Banner(img_url="https://picsum.photos/seed/nav-banner3/1200/350", link_url="https://github.com", sort=3,
           is_default=True, start_time=None, end_time=None),
    Banner(img_url="https://picsum.photos/seed/nav-banner4/1200/350", link_url="https://www.google.com", sort=4,
           is_default=True, start_time=None, end_time=None),
    Banner(img_url="https://picsum.photos/seed/nav-banner5/1200/350", link_url="https://www.amazon.com", sort=5,
           is_default=True, start_time=None, end_time=None),
]

# 国内环境种子数据
DOMESTIC_LINKS = {
    "AI 工具": [
        dict(title="豆包", url="https://www.doubao.com", desc="字节跳动 AI，超强上下文",
             icon="https://www.google.com/s2/favicons?domain=doubao.com&sz=128",
             detail="豆包是字节跳动推出的AI智能助手，拥有超强的长上下文理解能力，支持多轮对话、文档分析、代码生成等任务，是国内最受欢迎的AI对话工具之一。"),
        dict(title="文心一言", url="https://yiyan.baidu.com", desc="百度大语言模型",
             icon="https://www.google.com/s2/favicons?domain=yiyan.baidu.com&sz=128",
             detail="文心一言是百度基于文心大模型打造的AI对话平台，融合了百度在搜索、知识图谱和NLP领域的深厚积累，提供高质量的中文对话和内容生成服务。"),
        dict(title="Kimi", url="https://kimi.moonshot.cn", desc="月之暗面长文本利器",
             icon="https://www.google.com/s2/favicons?domain=kimi.moonshot.cn&sz=128",
             detail="Kimi是由月之暗面（Moonshot AI）开发的智能助手，以超长文本处理能力著称，可一次性处理数十万字的文档，在长文本理解和摘要方面表现卓越。"),
        dict(title="通义千问", url="https://tongyi.aliyun.com", desc="阿里全能 AI 助手",
             icon="https://www.google.com/s2/favicons?domain=tongyi.aliyun.com&sz=128",
             detail="通义千问是阿里巴巴推出的大规模语言模型，具备强大的中文理解和生成能力，支持文本创作、代码编写、数据分析等多种场景，与阿里云生态深度集成。"),
    ],
    "开发常用": [
        dict(title="Gitee", url="https://gitee.com", desc="国内最大代码托管平台",
             icon="https://www.google.com/s2/favicons?domain=gitee.com&sz=128",
             detail="Gitee是国内最大的代码托管和研发协作平台，提供Git仓库托管、代码审查、CI/CD、项目管理等一站式DevOps服务，拥有超过1200万开发者用户。"),
        dict(title="掘金", url="https://juejin.cn", desc="高质量技术社区",
             icon="https://www.google.com/s2/favicons?domain=juejin.cn&sz=128",
             detail="掘金是字节跳动旗下的高质量技术社区，汇聚了大量前端、后端、移动端等领域的技术文章和开源项目，是国内开发者学习交流的重要平台。"),
        dict(title="CSDN", url="https://www.csdn.net", desc="中文 IT 技术交流平台",
             icon="https://www.google.com/s2/favicons?domain=csdn.net&sz=128",
             detail="CSDN是中国最大的IT技术社区和服务平台，拥有数千万注册用户，提供技术博客、问答、下载、直播课程等服务，覆盖编程语言、AI、大数据等方向。"),
        dict(title="SegmentFault 思否", url="https://segmentfault.com", desc="开发者技术问答社区",
             icon="https://www.google.com/s2/favicons?domain=segmentfault.com&sz=128",
             detail="SegmentFault 思否是中国专业的开发者技术问答社区，提供高质量的技术问答、技术博客和线上黑客马拉松活动，汇聚了大量优秀的中文开发者。"),
    ],
    "影音娱乐": [
        dict(title="哔哩哔哩", url="https://www.bilibili.com", desc="B站年轻世代文化社区",
             icon="https://www.google.com/s2/favicons?domain=bilibili.com&sz=128",
             detail="哔哩哔哩（B站）是中国年轻世代高度聚集的文化社区和视频平台，涵盖动画、游戏、科技、生活等多元内容，拥有活跃的弹幕互动文化。"),
        dict(title="爱奇艺", url="https://www.iqiyi.com", desc="高清视频门户",
             icon="https://www.google.com/s2/favicons?domain=iqiyi.com&sz=128",
             detail="爱奇艺是中国领先的在线视频平台，提供海量高清电影、电视剧、综艺、动漫等正版视频内容，拥有大量独家自制剧和综艺节目。"),
        dict(title="腾讯视频", url="https://v.qq.com", desc="海量独家剧集",
             icon="https://www.google.com/s2/favicons?domain=v.qq.com&sz=128",
             detail="腾讯视频是腾讯旗下的在线视频平台，拥有大量独家版权内容和自制节目，覆盖电影、电视剧、综艺、体育赛事等多个品类。"),
        dict(title="网易云音乐", url="https://music.163.com", desc="音乐社区与播放器",
             icon="https://www.google.com/s2/favicons?domain=music.163.com&sz=128",
             detail="网易云音乐是一款以歌单、DJ节目、社交、地理位置为核心的音乐发现和分享平台，以其精准的个性化推荐和活跃的音乐社区闻名。"),
    ],
    "阅读资讯": [
        dict(title="少数派", url="https://sspai.com", desc="高效工作数字生活",
             icon="https://www.google.com/s2/favicons?domain=sspai.com&sz=128",
             detail="少数派致力于更好地运用数字产品和科学方法，帮助用户提升工作效率和生活品质，内容涵盖数码评测、效率工具、生活方式等多个领域。"),
        dict(title="知乎", url="https://www.zhihu.com", desc="高质量问答社区",
             icon="https://www.google.com/s2/favicons?domain=zhihu.com&sz=128",
             detail="知乎是中国领先的高质量问答社区和创作者聚集平台，汇聚了各行各业的专业人士，围绕各类话题进行深度讨论和知识分享。"),
        dict(title="澎湃新闻", url="https://www.thepaper.cn", desc="专注时政与思想",
             icon="https://www.google.com/s2/favicons?domain=thepaper.cn&sz=128",
             detail="澎湃新闻是专注时政与思想的全媒体新闻平台，以原创深度报道见长，覆盖时事、财经、思想、文化等领域，是国内严肃新闻的标杆。"),
        dict(title="36氪", url="https://36kr.com", desc="商业科技媒体先锋",
             icon="https://www.google.com/s2/favicons?domain=36kr.com&sz=128",
             detail="36氪是中国领先的商业新媒体平台，聚焦科技、创投、商业领域，提供前沿的行业资讯、深度分析和创业报道，是创业者和投资人的必读平台。"),
    ],
    "设计素材": [
        dict(title="站酷", url="https://www.zcool.com.cn", desc="设计师互动平台",
             icon="https://www.google.com/s2/favicons?domain=zcool.com.cn&sz=128",
             detail="站酷是中国最具影响力的设计师互动平台，汇聚了大量优秀设计师和原创作品，涵盖平面设计、UI设计、插画、摄影等多个创意领域。"),
        dict(title="花瓣网", url="https://huaban.com", desc="采集灵感图片素材",
             icon="https://www.google.com/s2/favicons?domain=huaban.com&sz=128",
             detail="花瓣网是一个图片采集和灵感发现平台，用户可以创建自己的画板收藏喜欢的图片，是设计师和创意工作者寻找灵感的重要工具。"),
        dict(title="Iconfont", url="https://www.iconfont.cn", desc="阿里巴巴矢量图标库",
             icon="https://www.google.com/s2/favicons?domain=iconfont.cn&sz=128",
             detail="Iconfont是阿里巴巴体验团队打造的矢量图标管理平台，提供海量免费矢量图标下载，支持在线编辑、颜色修改和多种格式导出。"),
        dict(title="UI中国", url="https://www.ui.cn", desc="用户体验设计平台",
             icon="https://www.google.com/s2/favicons?domain=ui.cn&sz=128",
             detail="UI中国是中国知名的用户体验设计平台，提供UI设计作品展示、设计教程、设计工具推荐等服务，是设计师学习交流和展示才华的社区。"),
    ],
    "办公效率": [
        dict(title="飞书", url="https://www.feishu.cn", desc="先进企业协作与管理",
             icon="https://www.google.com/s2/favicons?domain=feishu.cn&sz=128",
             detail="飞书是字节跳动推出的一站式协作平台，整合即时通讯、日历、文档、视频会议、OKR等功能，帮助企业实现高效协作和信息流转。"),
        dict(title="钉钉", url="https://www.dingtalk.com", desc="千万企业工作方式",
             icon="https://www.google.com/s2/favicons?domain=dingtalk.com&sz=128",
             detail="钉钉是阿里巴巴推出的企业级智能移动办公平台，提供即时通讯、视频会议、考勤打卡、审批流程等全面的数字化办公解决方案。"),
        dict(title="幕布", url="https://mubu.com", desc="极简大纲笔记工具",
             icon="https://www.google.com/s2/favicons?domain=mubu.com&sz=128",
             detail="幕布是一款结合了大纲笔记和思维导图的效率工具，帮助用户以层级结构组织和管理信息，支持一键生成思维导图，提升思考和写作效率。"),
        dict(title="语雀", url="https://www.yuque.com", desc="蚂蚁知识管理平台",
             icon="https://www.google.com/s2/favicons?domain=yuque.com&sz=128",
             detail="语雀是蚂蚁集团推出的知识管理和协作平台，提供文档编辑、知识库管理、团队协作等功能，支持Markdown和富文本编辑，适合技术文档和团队知识沉淀。"),
    ],
    "社交互联": [
        dict(title="微信网页版", url="https://web.wechat.com", desc="连接一切",
             icon="https://www.google.com/s2/favicons?domain=web.wechat.com&sz=128",
             detail="微信是腾讯推出的即时通讯工具，网页版支持在电脑上收发消息、传输文件，集成了朋友圈、公众号、小程序等丰富的社交和生活服务功能。"),
        dict(title="小红书", url="https://www.xiaohongshu.com", desc="标记我的生活",
             icon="https://www.google.com/s2/favicons?domain=xiaohongshu.com&sz=128",
             detail="小红书是一个生活方式分享平台，用户可以通过图文和短视频记录生活、分享购物心得和旅行攻略，是年轻人发现好物和种草的重要社区。"),
        dict(title="微博", url="https://weibo.com", desc="随时随地发现新鲜事",
             icon="https://www.google.com/s2/favicons?domain=weibo.com&sz=128",
             detail="微博是中国领先的社交媒体平台，用户可以发布文字、图片、视频等内容，关注热点事件和名人动态，是获取实时资讯和参与公共讨论的重要渠道。"),
        dict(title="豆瓣", url="https://www.douban.com", desc="书影音评分社区",
             icon="https://www.google.com/s2/favicons?domain=douban.com&sz=128",
             detail="豆瓣是中国独特的文化生活社区，提供图书、电影、音乐的评分和评论系统，用户可以在豆瓣发现优质文化内容、加入兴趣小组进行深度交流。"),
    ],
    "搜索引擎": [
        dict(title="百度", url="https://www.baidu.com", desc="最大的中文搜索引擎",
             icon="https://www.google.com/s2/favicons?domain=baidu.com&sz=128",
             detail="百度是中国最大的搜索引擎，提供网页、图片、视频、地图等全方位搜索服务，同时拥有百度百科、百度知道等知识产品，覆盖数十亿中文网页。"),
        dict(title="搜狗搜索", url="https://www.sogou.com", desc="微信公众号搜索",
             icon="https://www.google.com/s2/favicons?domain=sogou.com&sz=128",
             detail="搜狗搜索是搜狐旗下的搜索引擎，特色功能包括微信公众号内容搜索和知乎搜索，能够索搜到其他搜索引擎覆盖不到的优质中文内容。"),
        dict(title="360搜索", url="https://www.so.com", desc="安全可信赖搜索",
             icon="https://www.google.com/s2/favicons?domain=so.com&sz=128",
             detail="360搜索是奇虎360旗下的搜索引擎，以安全、可信赖为特色，提供网页、新闻、图片、视频等搜索服务，并结合360安全卫士提供安全上网保护。"),
        dict(title="秘塔AI搜索", url="https://metaso.cn", desc="AI驱动的新一代搜索",
             icon="https://www.google.com/s2/favicons?domain=metaso.cn&sz=128",
             detail="秘塔AI搜索是一款结合大语言模型的智能搜索引擎，能够理解用户自然语言提问，直接给出结构化答案并附带信息来源，大幅提升搜索效率。"),
    ],
}

# 海外环境种子数据
OVERSEAS_LINKS = {
    "AI 工具": [
        dict(title="ChatGPT", url="https://chat.openai.com", desc="OpenAI，行业标杆",
             icon="https://www.google.com/s2/favicons?domain=chat.openai.com&sz=128",
             detail="ChatGPT 是由 OpenAI 开发的大语言模型对话助手，支持多轮对话、代码生成、文本创作等多种任务，是目前全球最流行的 AI 聊天工具，引领了生成式AI浪潮。"),
        dict(title="Claude", url="https://claude.ai", desc="Anthropic，高效编码",
             icon="https://www.google.com/s2/favicons?domain=claude.ai&sz=128",
             detail="Claude 是 Anthropic 公司推出的大语言模型，以安全性、准确性和超长上下文能力著称，在代码生成与分析、复杂推理和长文档处理方面表现极为出色。"),
        dict(title="Midjourney", url="https://midjourney.com", desc="AI 绘画之王",
             icon="https://www.google.com/s2/favicons?domain=midjourney.com&sz=128",
             detail="Midjourney 是全球领先的 AI 图像生成工具，用户通过自然语言描述即可生成高质量艺术作品，广泛应用于平面设计、概念插画和创意视觉领域。"),
        dict(title="Perplexity", url="https://www.perplexity.ai", desc="AI 搜索引擎",
             icon="https://www.google.com/s2/favicons?domain=perplexity.ai&sz=128",
             detail="Perplexity 是一款AI驱动的新一代搜索引擎，结合大语言模型与实时网络检索，能够直接给出结构化答案并附带引用来源，大幅提升信息获取效率。"),
    ],
    "开发常用": [
        dict(title="GitHub", url="https://github.com", desc="全球最大开源社区",
             icon="https://www.google.com/s2/favicons?domain=github.com&sz=128",
             detail="GitHub 是全球最大的代码托管和协作开发平台，支持 Git 版本控制、Actions CI/CD、Issues、Projects 等功能，拥有超过一亿开发者用户和数亿个代码仓库。"),
        dict(title="Stack Overflow", url="https://stackoverflow.com", desc="全球程序员问答",
             icon="https://www.google.com/s2/favicons?domain=stackoverflow.com&sz=128",
             detail="Stack Overflow 是全球最活跃的程序员问答社区，汇聚了数千万条编程相关的技术问答，几乎涵盖所有编程语言和技术栈，是开发者解决问题的首选平台。"),
        dict(title="VS Code", url="https://code.visualstudio.com", desc="最强轻量编辑器",
             icon="https://www.google.com/s2/favicons?domain=code.visualstudio.com&sz=128",
             detail="Visual Studio Code 是微软推出的免费开源代码编辑器，拥有极其丰富的扩展插件生态，支持智能补全、调试、Git集成等功能，连续多年位居开发者工具榜首。"),
        dict(title="CodePen", url="https://codepen.io", desc="前端在线代码编辑器",
             icon="https://www.google.com/s2/favicons?domain=codepen.io&sz=128",
             detail="CodePen 是一个面向前端开发者的在线代码编辑器和社区，支持实时预览 HTML、CSS、JavaScript 代码效果，是学习和展示前端技术创意的绝佳平台。"),
    ],
    "影音娱乐": [
        dict(title="YouTube", url="https://www.youtube.com", desc="全球最大视频网站",
             icon="https://www.google.com/s2/favicons?domain=youtube.com&sz=128",
             detail="YouTube 是全球最大的视频分享平台，拥有数十亿用户，涵盖娱乐、教育、科技、音乐等海量内容，支持创作者上传和直播，是全球最主流的视频消费渠道。"),
        dict(title="Netflix", url="https://www.netflix.com", desc="优质流媒体影视",
             icon="https://www.google.com/s2/favicons?domain=netflix.com&sz=128",
             detail="Netflix 是全球领先的流媒体娱乐服务，提供大量原创电影、剧集和纪录片，以高质量原创内容和个性化推荐算法著称，用户遍布全球190多个国家。"),
        dict(title="Spotify", url="https://www.spotify.com", desc="正版流媒体音乐",
             icon="https://www.google.com/s2/favicons?domain=spotify.com&sz=128",
             detail="Spotify 是全球最大的正版音乐流媒体平台之一，拥有超过一亿首歌曲，提供个性化推荐、播放列表和播客服务，支持免费和付费订阅模式。"),
        dict(title="Twitch", url="https://www.twitch.tv", desc="全球最大游戏直播平台",
             icon="https://www.google.com/s2/favicons?domain=twitch.tv&sz=128",
             detail="Twitch 是全球最大的游戏直播和流媒体平台，以电竞赛事和游戏实况直播为核心，同时涵盖音乐、创意艺术和聊天等多元化直播内容。"),
    ],
    "阅读资讯": [
        dict(title="Medium", url="https://medium.com", desc="高质量深度阅读",
             icon="https://www.google.com/s2/favicons?domain=medium.com&sz=128",
             detail="Medium 是一个开放的在线发布平台，汇聚了大量高质量的深度文章，涵盖科技、商业、文化等领域，任何人都可以在此发布和阅读有深度的内容。"),
        dict(title="Reddit", url="https://www.reddit.com", desc="全球最热聚合论坛",
             icon="https://www.google.com/s2/favicons?domain=reddit.com&sz=128",
             detail="Reddit 是全球最大的社交新闻聚合和讨论网站，拥有数百万个子版块（Subreddit），覆盖几乎所有话题，由用户投票决定内容排名，是互联网文化的重要发源地。"),
        dict(title="Twitter/X", url="https://x.com", desc="全球实时动态",
             icon="https://www.google.com/s2/favicons?domain=x.com&sz=128",
             detail="Twitter（现更名为X）是全球最主流的实时信息社交平台，用户可以通过短消息分享观点、追踪热点新闻和关注各领域意见领袖，是获取全球实时资讯的首选。"),
        dict(title="Hacker News", url="https://news.ycombinator.com", desc="科技创投资讯热榜",
             icon="https://www.google.com/s2/favicons?domain=news.ycombinator.com&sz=128",
             detail="Hacker News 是 Y Combinator 运营的科技新闻聚合社区，聚焦计算机科学、编程技术和创业领域，以高质量的用户讨论和严格的社区管理著称。"),
    ],
    "设计素材": [
        dict(title="Pinterest", url="https://www.pinterest.com", desc="全球灵感发现平台",
             icon="https://www.google.com/s2/favicons?domain=pinterest.com&sz=128",
             detail="Pinterest 是全球最大的图片灵感发现和收藏平台，用户可以通过瀑布流浏览和采集设计、摄影、时尚、家居等领域的创意图片，构建个人灵感画板。"),
        dict(title="Dribbble", url="https://dribbble.com", desc="顶尖设计师交流",
             icon="https://www.google.com/s2/favicons?domain=dribbble.com&sz=128",
             detail="Dribbble 是全球顶尖的设计师社区和作品展示平台，汇聚了UI/UX、插画、动画、品牌设计等领域的优秀作品，是设计师展示才华和获取灵感的首选。"),
        dict(title="Behance", url="https://www.behance.net", desc="Adobe 旗下作品展示",
             icon="https://www.google.com/s2/favicons?domain=behance.net&sz=128",
             detail="Behance 是 Adobe 旗下的创意作品展示平台，支持设计师上传完整的项目案例，涵盖平面设计、摄影、UI/UX、建筑等多个创意领域，是全球最大的创意人才库。"),
        dict(title="Unsplash", url="https://unsplash.com", desc="免费高清图库",
             icon="https://www.google.com/s2/favicons?domain=unsplash.com&sz=128",
             detail="Unsplash 是全球最受欢迎的免费高清图片库，提供数百万张高质量摄影图片，全部免费用于商业和个人项目，是设计师和内容创作者的必备素材来源。"),
    ],
    "办公效率": [
        dict(title="Notion", url="https://www.notion.so", desc="全能数字工作区",
             icon="https://www.google.com/s2/favicons?domain=notion.so&sz=128",
             detail="Notion 是一款集文档、知识库、项目管理、数据库于一体的全能工作空间工具，以其极高的灵活性和丰富的模板生态著称，深受全球团队和个人用户喜爱。"),
        dict(title="Slack", url="https://slack.com", desc="高效团队沟通",
             icon="https://www.google.com/s2/favicons?domain=slack.com&sz=128",
             detail="Slack 是全球最流行的企业级即时通讯和协作平台，支持频道化沟通、文件共享和第三方应用集成，大幅提升团队沟通效率，被全球数万家企业采用。"),
        dict(title="Google Workspace", url="https://workspace.google.com", desc="云端协同办公",
             icon="https://www.google.com/s2/favicons?domain=workspace.google.com&sz=128",
             detail="Google Workspace 是谷歌推出的一站式云端办公套件，整合了Gmail、Google Docs、Sheets、Drive、Meet等工具，支持多人实时协作编辑。"),
        dict(title="Trello", url="https://trello.com", desc="看板式项目管理",
             icon="https://www.google.com/s2/favicons?domain=trello.com&sz=128",
             detail="Trello 是一款基于看板方法论的项目管理工具，通过卡片、列表和面板的直观方式管理任务和项目进度，简单易用且支持丰富的Power-Up扩展插件。"),
    ],
    "社交互联": [
        dict(title="Instagram", url="https://www.instagram.com", desc="捕捉生活瞬间",
             icon="https://www.google.com/s2/favicons?domain=instagram.com&sz=128",
             detail="Instagram 是全球最受欢迎的图片和短视频社交平台，用户可以通过照片、Stories和Reels分享生活瞬间，也是品牌营销和网红经济的重要阵地。"),
        dict(title="Facebook", url="https://www.facebook.com", desc="连接全世界",
             icon="https://www.google.com/s2/favicons?domain=facebook.com&sz=128",
             detail="Facebook 是全球最大的社交网络平台，拥有超过30亿月活用户，支持动态分享、群组交流、 Marketplace交易和Messenger即时通讯，连接全球用户。"),
        dict(title="TikTok", url="https://www.tiktok.com", desc="全球短视频风靡",
             icon="https://www.google.com/s2/favicons?domain=tiktok.com&sz=128",
             detail="TikTok（抖音海外版）是全球增长最快的短视频社交平台，以智能推荐算法和创意内容生态著称，引领了全球短视频和创作者经济浪潮。"),
        dict(title="Discord", url="https://discord.com", desc="游戏玩家与社群语音",
             icon="https://www.google.com/s2/favicons?domain=discord.com&sz=128",
             detail="Discord 最初为游戏玩家设计的语音和文字通讯工具，现已发展为全球最大的社群平台之一，支持服务器、频道、机器人等丰富的社群管理功能。"),
    ],
    "搜索引擎": [
        dict(title="Google", url="https://www.google.com", desc="全球最强搜索引擎",
             icon="https://www.google.com/s2/favicons?domain=google.com&sz=128",
             detail="Google 是全球最大的搜索引擎，索引了数千亿网页，提供网页、图片、视频、地图、学术等全方位搜索服务，同时拥有Gmail、Drive等强大的生态产品。"),
        dict(title="DuckDuckGo", url="https://duckduckgo.com", desc="注重隐私保护搜索",
             icon="https://www.google.com/s2/favicons?domain=duckduckgo.com&sz=128",
             detail="DuckDuckGo 是一款以隐私保护为核心的搜索引擎，不追踪用户搜索记录、不构建用户画像，在注重隐私的用户群体中享有极高声誉。"),
        dict(title="Bing", url="https://www.bing.com", desc="微软必应与 AI 搜索",
             icon="https://www.google.com/s2/favicons?domain=bing.com&sz=128",
             detail="Bing 是微软推出的搜索引擎，已深度集成了 Copilot AI 能力，支持对话式搜索和AI生成答案，同时提供高质量的图片和视频搜索体验。"),
        dict(title="Wolfram Alpha", url="https://www.wolframalpha.com", desc="计算知识引擎",
             icon="https://www.google.com/s2/favicons?domain=wolframalpha.com&sz=128",
             detail="Wolfram Alpha 是一款独特的计算知识引擎，不同于传统网页搜索，它能直接计算和回答数学、科学、工程等领域的结构化问题，是学术研究的强力工具。"),
    ],
}


def seed():
    db = SessionLocal()
    try:
        if db.query(User).count() == 0:
            db.add(User(username="admin", password=md5("admin123")))

            # 根据 REGION 选择数据集
            links_data = DOMESTIC_LINKS if REGION == "domestic" else OVERSEAS_LINKS

            cats = []
            for i, (cat_name, items) in enumerate(links_data.items(), start=1):
                c = Category(name=cat_name, sort_order=i)
                db.add(c)
                cats.append((c, items))
            db.flush()

            for c, items in cats:
                for item in items:
                    db.add(Link(cat_id=c.id, **item))

            # 至少 5 张 Banner，保证 Swiper 3D coverflow loop 正常运行
            db.add_all(SEED_BANNERS)
            db.commit()
    finally:
        db.close()

seed()

# ── FastAPI App ──
app = FastAPI(title="导航站")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def client_ip(req):
    f = req.headers.get("x-forwarded-for")
    return f.split(",")[0].strip() if f else (req.client.host if req.client else "unknown")

# ── JWT Auth Dependency ──
def verify_token(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "未授权：请先登录")
    token = authorization[7:]
    try:
        payload = jwt_decode(token)
        return payload
    except Exception:
        raise HTTPException(401, "Token 无效或已过期，请重新登录")

# ── Pydantic Schemas ──
class LoginReq(BaseModel):
    username: str
    password: str
    captcha_id: str
    captcha_code: str

class UserUp(BaseModel):
    username: Optional[str] = None
    password: Optional[str] = None
    is_enabled: Optional[bool] = None

class CatIn(BaseModel):
    name: str
    sort_order: int = 0
class CatUp(BaseModel):
    name: Optional[str] = None
    sort_order: Optional[int] = None
    is_enabled: Optional[bool] = None

class LinkIn(BaseModel):
    cat_id: int
    title: str
    url: str
    desc: str = ""
    icon: str = ""
    detail: str = ""
class LinkUp(BaseModel):
    cat_id: Optional[int] = None
    title: Optional[str] = None
    url: Optional[str] = None
    desc: Optional[str] = None
    icon: Optional[str] = None
    detail: Optional[str] = None
    is_enabled: Optional[bool] = None

class BanIn(BaseModel):
    img_url: str
    link_url: str = ""
    sort: int = 0
    is_default: bool = False
    start_time: Optional[str] = None
    end_time: Optional[str] = None
class BanUp(BaseModel):
    img_url: Optional[str] = None
    link_url: Optional[str] = None
    sort: Optional[int] = None
    is_enabled: Optional[bool] = None
    is_default: Optional[bool] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None

def ban_to_dict(b):
    return {
        "id": b.id, "img_url": b.img_url, "link_url": b.link_url, "sort": b.sort,
        "is_enabled": b.is_enabled, "is_default": b.is_default,
        "start_time": b.start_time.isoformat() if b.start_time else None,
        "end_time": b.end_time.isoformat() if b.end_time else None,
    }

# ── Banner Smart Selection ──
def get_smart_banners(db):
    """智能广告筛选：手动开关 + 档期时间窗口 + 正式/默认补位逻辑（至少返回5条）"""
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # 1. 获取正式广告（非默认、手动开启、档期生效），按 sort 升序
    active = db.query(Banner).filter(
        Banner.is_enabled == True,
        Banner.is_default == False
    ).order_by(Banner.sort).all()

    # 过滤时间窗口：start_time 为空或 <= now，end_time 为空或 > now
    result = []
    for b in active:
        if (b.start_time is None or b.start_time <= now) and \
           (b.end_time is None or b.end_time > now):
            result.append(b)

    # 2. 若正式广告不足 5 条，用默认广告补位（同样需满足手动开启）
    if len(result) < 5:
        defaults = db.query(Banner).filter(
            Banner.is_enabled == True,
            Banner.is_default == True
        ).order_by(Banner.sort).all()
        needed = 5 - len(result)
        result.extend(defaults[:needed])

    return [ban_to_dict(b) for b in result]

# ── Public API (no auth) ──
@app.get("/api/init")
def api_init(request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    log = db.query(VisitLog).filter(VisitLog.ip == ip).first()
    if log:
        log.visit_count += 1
        log.last_visit = datetime.now(timezone.utc)
    else:
        db.add(VisitLog(ip=ip, visit_count=1, last_visit=datetime.now(timezone.utc)))
    db.commit()
    cats = db.query(Category).filter(Category.is_enabled == True).order_by(Category.sort_order).all()
    result = []
    for c in cats:
        lks = db.query(Link).filter(Link.cat_id == c.id, Link.is_enabled == True).all()
        result.append({"id": c.id, "name": c.name, "sort_order": c.sort_order,
            "links": [{"id": l.id, "title": l.title, "url": l.url, "desc": l.desc, "icon": l.icon, "detail": l.detail} for l in lks]})
    banners = get_smart_banners(db)
    return {"categories": result, "banners": banners}

# ── Captcha (no auth) ──
@app.get("/api/captcha")
def api_captcha():
    a = secrets.randbelow(20) + 1
    b = secrets.randbelow(20) + 1
    ops = [("+", a + b), ("-", a - b if a >= b else b - a), ("×", a * b)]
    op_sym, ans = ops[secrets.randbelow(3)]
    if op_sym == "-" and a < b:
        a, b = b, a
    cid = gen_captcha_id()
    captcha_store[cid] = str(ans)
    question = f"{a} {op_sym} {b} = ?"
    return {"captcha_id": cid, "question": question}

# ── Login (no auth, requires captcha) ──
@app.post("/api/login")
def api_login(req: LoginReq, db: Session = Depends(get_db)):
    expected = captcha_store.pop(req.captcha_id, None)
    if not expected or expected != req.captcha_code.strip():
        raise HTTPException(400, "验证码错误或已过期")
    u = db.query(User).filter(User.username == req.username, User.password == md5(req.password)).first()
    if not u:
        raise HTTPException(401, "用户名或密码错误")
    token = jwt_encode({
        "uid": u.id, "username": u.username,
        "exp": (datetime.now(timezone.utc) + timedelta(hours=JWT_EXP_HOURS)).timestamp()
    })
    return {"token": token, "username": u.username}

# ── Protected Admin APIs ──
@app.get("/api/dashboard")
def api_dashboard(db: Session = Depends(get_db), user=Depends(verify_token)):
    total = db.query(func.sum(VisitLog.visit_count)).scalar() or 0
    uv = db.query(VisitLog).count()
    top = db.query(VisitLog).order_by(VisitLog.visit_count.desc()).limit(10).all()
    return {"total_visits": total, "unique_ips": uv,
        "top_visitors": [{"ip": t.ip, "visit_count": t.visit_count, "last_visit": t.last_visit.isoformat() if t.last_visit else None} for t in top]}

@app.get("/api/categories")
def list_cats(db: Session = Depends(get_db)):
    return [{"id": c.id, "name": c.name, "sort_order": c.sort_order, "is_enabled": c.is_enabled}
            for c in db.query(Category).order_by(Category.sort_order).all()]
@app.post("/api/categories")
def create_cat(b: CatIn, db: Session = Depends(get_db), user=Depends(verify_token)):
    c = Category(name=b.name, sort_order=b.sort_order)
    db.add(c); db.commit(); db.refresh(c)
    return {"id": c.id, "name": c.name, "sort_order": c.sort_order}
@app.put("/api/categories/{cid}")
def update_cat(cid: int, b: CatUp, db: Session = Depends(get_db), user=Depends(verify_token)):
    c = db.get(Category, cid)
    if not c:
        raise HTTPException(404)
    for k, v in b.dict(exclude_unset=True).items():
        setattr(c, k, v)
    db.commit()
    return {"id": c.id}
@app.delete("/api/categories/{cid}")
def delete_cat(cid: int, db: Session = Depends(get_db), user=Depends(verify_token)):
    db.query(Category).filter(Category.id == cid).delete()
    db.query(Link).filter(Link.cat_id == cid).delete()
    db.commit()
    return {"ok": True}

@app.get("/api/links")
def list_links(cat_id: Optional[int] = None, db: Session = Depends(get_db)):
    q = db.query(Link)
    if cat_id is not None:
        q = q.filter(Link.cat_id == cat_id)
    return [{"id": l.id, "cat_id": l.cat_id, "title": l.title, "url": l.url,
             "desc": l.desc, "icon": l.icon, "detail": l.detail, "is_enabled": l.is_enabled} for l in q.all()]
@app.post("/api/links")
def create_link(b: LinkIn, db: Session = Depends(get_db), user=Depends(verify_token)):
    l = Link(**b.dict())
    db.add(l); db.commit(); db.refresh(l)
    return {"id": l.id}
@app.put("/api/links/{lid}")
def update_link(lid: int, b: LinkUp, db: Session = Depends(get_db), user=Depends(verify_token)):
    l = db.get(Link, lid)
    if not l:
        raise HTTPException(404)
    for k, v in b.dict(exclude_unset=True).items():
        setattr(l, k, v)
    db.commit()
    return {"id": l.id}
@app.delete("/api/links/{lid}")
def delete_link(lid: int, db: Session = Depends(get_db), user=Depends(verify_token)):
    db.query(Link).filter(Link.id == lid).delete()
    db.commit()
    return {"ok": True}

@app.get("/api/banners")
def list_banners(db: Session = Depends(get_db), user=Depends(verify_token)):
    return [ban_to_dict(b) for b in db.query(Banner).order_by(Banner.sort).all()]
@app.post("/api/banners")
def create_banner(b: BanIn, db: Session = Depends(get_db), user=Depends(verify_token)):
    st = datetime.fromisoformat(b.start_time) if b.start_time else None
    et = datetime.fromisoformat(b.end_time) if b.end_time else None
    bn = Banner(img_url=b.img_url, link_url=b.link_url, sort=b.sort,
                is_default=b.is_default, start_time=st, end_time=et)
    db.add(bn); db.commit(); db.refresh(bn)
    return {"id": bn.id}
@app.put("/api/banners/{bid}")
def update_banner(bid: int, b: BanUp, db: Session = Depends(get_db), user=Depends(verify_token)):
    bn = db.get(Banner, bid)
    if not bn:
        raise HTTPException(404)
    for k, v in b.dict(exclude_unset=True).items():
        if k in ("start_time", "end_time"):
            v = datetime.fromisoformat(v) if v else None
        setattr(bn, k, v)
    db.commit()
    return {"id": bn.id}
@app.delete("/api/banners/{bid}")
def delete_banner(bid: int, db: Session = Depends(get_db), user=Depends(verify_token)):
    db.query(Banner).filter(Banner.id == bid).delete()
    db.commit()
    return {"ok": True}

@app.get("/api/users")
def list_users(db: Session = Depends(get_db), user=Depends(verify_token)):
    return [{"id": u.id, "username": u.username, "is_enabled": u.is_enabled}
            for u in db.query(User).all()]
@app.put("/api/users/{uid}")
def update_user(uid: int, b: UserUp, db: Session = Depends(get_db), user=Depends(verify_token)):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404)
    data = b.dict(exclude_unset=True)
    if "password" in data and data["password"]:
        data["password"] = md5(data["password"])
    for k, v in data.items():
        setattr(u, k, v)
    db.commit()
    return {"id": u.id}
@app.delete("/api/users/{uid}")
def delete_user(uid: int, db: Session = Depends(get_db), user=Depends(verify_token)):
    db.query(User).filter(User.id == uid).delete()
    db.commit()
    return {"ok": True}

# ── Static Files ──
@app.get("/")
def index():
    return FileResponse("index.html")

@app.get("/admin.html")
def admin_page():
    return FileResponse("admin.html")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

import sqlite3
import uuid
from datetime import datetime

from dotenv import load_dotenv
from langchain_openai import OpenAIEmbeddings
from langchain_qdrant import QdrantVectorStore
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams
from qdrant_client.models import Distance, VectorParams, PayloadSchemaType # +++ 新增 PayloadSchemaType
import os

load_dotenv()
# 1. 获取当前 episodic_manager.py 文件的绝对目录
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
# 2. 向上退两层，到达 backend 目录 (对应路径 backend/app/memory -> backend)
BACKEND_DIR = os.path.dirname(CURRENT_DIR)
# 3. 拼接出坚如磐石的绝对路径：/home/helanfxz/旅行助手/backend/data/trips.db
DEFAULT_DB_PATH = os.path.join(BACKEND_DIR, "data", "trips.db")
class EpisodicMemoryManager:
    def __init__(self, sqlite_path=DEFAULT_DB_PATH, qdrant_collection="user_feedback_v2"):
        # ==========================================
        # 1. 初始化 SQLite (结构化元数据大脑)
        # ==========================================
        self.sqlite_path = sqlite_path
        self._init_sqlite()

        # ==========================================
        # 2. 初始化 Qdrant (非结构化语义大脑)
        # ==========================================
        self.qdrant_collection = qdrant_collection
        self.qdrant_client = QdrantClient(
            url=os.getenv("QDRANT_URL"),
            api_key=os.getenv("QDRANT_API_KEY")
        )
        self.embeddings = OpenAIEmbeddings(
            model=os.getenv("EMBED_MODEL_NAME"),
            api_key=os.getenv("EMBED_API_KEY"),
            base_url=os.getenv("EMBED_BASE_URL"),
            check_embedding_ctx_length=False
        )
        self._init_qdrant()

        self.vector_store = QdrantVectorStore(
            client=self.qdrant_client,
            collection_name=self.qdrant_collection,
            embedding=self.embeddings
        )

    def _init_sqlite(self):
        """建表：只存结构化的硬指标"""
        conn = sqlite3.connect(self.sqlite_path)
        cursor = conn.cursor()
        cursor.execute('''
                       CREATE TABLE IF NOT EXISTS trip_history
                       (
                           trip_id
                           TEXT
                           PRIMARY
                           KEY,
                           user_id
                           TEXT,
                           city
                           TEXT,
                           rating
                           INTEGER,
                           feedback_text
                           TEXT,
                           created_at
                           TIMESTAMP
                       )
                       ''')
        conn.commit()
        conn.close()

    def _init_qdrant(self):
        """建集合：准备存放向量化的评价，并建立高频过滤索引"""
        if not self.qdrant_client.collection_exists(self.qdrant_collection):
            print(f"🔧 正在创建情景记忆向量库: {self.qdrant_collection}")
            sample_vector = self.embeddings.embed_query("test")

            # 1. 创建集合
            self.qdrant_client.create_collection(
                collection_name=self.qdrant_collection,
                vectors_config=VectorParams(size=len(sample_vector), distance=Distance.COSINE),
            )

            # 2. +++ 核心修复：为 user_id 建立关键字索引 +++
            self.qdrant_client.create_payload_index(
                collection_name=self.qdrant_collection,
                field_name="metadata.user_id",
                field_schema=PayloadSchemaType.KEYWORD,
            )
            print("✅ 集合及 User ID 过滤索引创建成功！")

    # ==========================================
    # 核心动作 A：写入记忆 (一键双写)
    # ==========================================
    def save_experience(self, user_id: str, city: str, rating: int, feedback_text: str):
        trip_id = str(uuid.uuid4())

        # 1. 存入 SQLite
        conn = sqlite3.connect(self.sqlite_path)
        cursor = conn.cursor()
        cursor.execute(
            'INSERT INTO trip_history VALUES (?, ?, ?, ?, ?, ?)',
            (trip_id, user_id, city, rating, feedback_text, datetime.now())
        )
        conn.commit()
        conn.close()

        # 2. 存入 Qdrant (重点：把 trip_id 和 user_id 作为 metadata 绑定进去！)
        from langchain_core.documents import Document
        doc = Document(
            page_content=feedback_text,
            metadata={
                "trip_id": trip_id,
                "user_id": user_id,
                "city": city,
                "rating": rating
            }
        )
        self.vector_store.add_documents([doc])
        print(f"✅ 情景记忆已归档: 用户 {user_id} 去 {city} 的经历 (评分: {rating})")

    # ==========================================
    # 核心动作 B：唤醒记忆
    # ==========================================
    def recall_lessons(self, user_id: str, current_request_text: str, k: int = 2) -> str:
        """
        根据用户当前的新需求，捞取他历史上最相关的吐槽或经验。
        """
        # 注意这里的 filter：我们只在 Qdrant 里搜索当前这个 user_id 的记忆！
        # 坚决不能把张三的差评用到李四的行程上。
        from qdrant_client.http import models
        user_filter = models.Filter(
            must=[models.FieldCondition(key="metadata.user_id", match=models.MatchValue(value=user_id))]
        )

        docs = self.vector_store.similarity_search(
            current_request_text,
            k=k,
            filter=user_filter
        )

        if not docs:
            return "该用户暂无相关历史经历反馈。"

        lessons = []
        for d in docs:
            city = d.metadata.get('city', '某地')
            rating = d.metadata.get('rating', '无评分')
            lessons.append(f"- 曾在【{city}】的经历(评分{rating}星): {d.page_content}")

        return "\n".join(lessons)
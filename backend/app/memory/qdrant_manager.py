from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams
from langchain_openai import OpenAIEmbeddings

# ✅ 核心改动：使用官方最新的 QdrantVectorStore 替代旧版的 Qdrant
from langchain_qdrant import QdrantVectorStore

import os
from dotenv import load_dotenv


class QdrantSemanticMemory:
    def __init__(self, collection_name="travel_guides_v2"):
        load_dotenv()
        self.collection_name = collection_name

        # 1. 连接 Qdrant
        self.client = QdrantClient(
            url=os.getenv("QDRANT_URL"),
            api_key=os.getenv("QDRANT_API_KEY")
        )

        # 2. 初始化嵌入模型
        self.embeddings = OpenAIEmbeddings(
            model=os.getenv("EMBED_MODEL_NAME"),
            api_key=os.getenv("EMBED_API_KEY"),
            base_url=os.getenv("EMBED_BASE_URL"),
            check_embedding_ctx_length=False
        )

        # 3. 自动探测维度并建表
        if not self.client.collection_exists(self.collection_name):
            print(f"🔧 检测到集合 '{self.collection_name}' 不存在，准备自动创建...")
            sample_vector = self.embeddings.embed_query("测试维度")
            actual_dim = len(sample_vector)
            print(f"📏 探测到当前大模型的向量维度为: {actual_dim}")

            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(size=actual_dim, distance=Distance.COSINE),
            )
            print("✅ 集合自动创建成功！")

        # 4. ✅ 核心改动：使用 QdrantVectorStore 绑定
        self.vector_store = QdrantVectorStore(
            client=self.client,
            collection_name=self.collection_name,
            embedding=self.embeddings  # ⚠️ 注意这里变成了单数的 embedding
        )

    def ingest_local_docs(self, file_path: str):
        """将本地 txt/md 文档切片并存入 Qdrant"""
        from langchain_community.document_loaders import TextLoader
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        loader = TextLoader(file_path)
        documents = loader.load()

        text_splitter = RecursiveCharacterTextSplitter(chunk_size=600, chunk_overlap=60)
        texts = text_splitter.split_documents(documents)

        self.vector_store.add_documents(texts)
        print(f"✅ 已成功将 {file_path} 存入语义记忆库")

    def search_knowledge(self, query: str, k: int = 3):
        """语义检索：根据查询语句找出最相关的 K 条攻略"""
        docs = self.vector_store.similarity_search(query, k=k)
        return "\n\n".join([doc.page_content for doc in docs])

    async def search_knowledge_async(self, query: str, k: int = 3):
        """异步语义检索，返回 (doc_id, page_content) 列表"""
        docs = await self.vector_store.asimilarity_search(query, k=k)
        return [(doc.metadata.get("_id", doc.page_content), doc.page_content) for doc in docs]
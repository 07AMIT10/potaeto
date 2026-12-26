"""Governed memory module: service, repository, vector index, and briefings."""

from app.modules.memory.embeddings import (
    EMBEDDING_DIM,
    cosine_similarity,
    deserialize_float32,
    generate_embedding,
    serialize_float32,
)
from app.modules.memory.executive import ExecutiveService
from app.modules.memory.indexer import MemoryIndexer
from app.modules.memory.repo import Memory, MemoryRepo
from app.modules.memory.service import MemoryService
from app.modules.memory.tools import MemoryTools

__all__ = [
    "EMBEDDING_DIM",
    "ExecutiveService",
    "Memory",
    "MemoryIndexer",
    "MemoryRepo",
    "MemoryService",
    "MemoryTools",
    "cosine_similarity",
    "deserialize_float32",
    "generate_embedding",
    "serialize_float32",
]

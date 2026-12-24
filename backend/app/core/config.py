"""
Application configuration and settings
"""

from typing import List, Union
from pydantic_settings import BaseSettings
from pydantic import Field, field_validator


class Settings(BaseSettings):
    """Application settings"""
    
    # API Settings
    API_V1_STR: str = "/api/v1"
    PROJECT_NAME: str = "Cognitive Traces API"
    
    # CORS
    CORS_ORIGINS: Union[List[str], str] = Field(
        default="http://localhost:3000,http://localhost:3001",
        description="Allowed CORS origins (comma-separated or JSON array)"
    )
    
    @field_validator('CORS_ORIGINS', mode='before')
    @classmethod
    def parse_cors_origins(cls, v):
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(',')]
        return v
    
    # AI Models
    ANTHROPIC_API_KEY: str = Field(default="", description="Anthropic API key for Claude")
    OPENAI_API_KEY: str = Field(default="", description="OpenAI API key for GPT-4o")
    
    # Analyst Model (Claude 3.5 Sonnet)
    ANALYST_MODEL: str = "claude-3-5-sonnet-20241022"
    
    # Critic and Judge Model (GPT-4o)
    CRITIC_MODEL: str = "gpt-4o"
    JUDGE_MODEL: str = "gpt-4o"
    
    # Database
    DATABASE_URL: str = Field(
        default="postgresql://postgres:postgres@localhost:5432/cognitive_traces",
        description="PostgreSQL database URL"
    )

    NEXTAUTH_SECRET: str = Field(
        default="",
        description="Shared secret used to verify HS256 JWTs minted by the NextAuth frontend",
    )

    ALLOW_LOCAL_MODELS: bool = Field(
        default=True,
        description="Let visitors use model servers on this machine and its network (local development only)",
    )

    SIMILARITY_MODEL_DIR: str = Field(
        default="models/all-MiniLM-L6-v2",
        description="Folder of the sentence model for the disagreement score; filled at the first use when it is empty",
    )

    # Redis
    REDIS_URL: str = Field(default="redis://localhost:6379/0", description="Redis URL")
    
    # Celery
    CELERY_BROKER_URL: str = Field(default="redis://localhost:6379/1", description="Celery broker URL")
    CELERY_RESULT_BACKEND: str = Field(default="redis://localhost:6379/2", description="Celery result backend")
    
    # File Upload
    MAX_UPLOAD_SIZE: int = 25 * 1024 * 1024  # 25MB
    UPLOAD_DIR: str = "uploads"
    
    # On a public server: uploads and results are kept up to this size, the oldest are deleted when something new comes.
    # 0 (the default) never deletes. What is older than DATA_KEEP_BEFORE (a day, 2027-01-01) is always kept.
    DATA_BUDGET_MB: int = 0
    DATA_KEEP_BEFORE: str = ""
    
    # Annotation Settings
    BATCH_SIZE: int = 50
    ACTIVE_LEARNING_THRESHOLD: float = 0.01  # Top 1% disagreement cases
    
    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()


import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BACKEND_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(BACKEND_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    api_title: str = os.getenv("API_TITLE", "Document Extraction API")
    api_version: str = os.getenv("API_VERSION", "0.1.0")
    mongodb_uri: str = os.getenv("MONGODB_URI", "mongodb://localhost:27017")
    mongodb_database: str = os.getenv("MONGODB_DATABASE", "ProfServ")
    gridfs_bucket_name: str = os.getenv(
        "GRIDFS_BUCKET_NAME", "document_files"
    )
    openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "")
    openrouter_model: str = os.getenv(
        "OPENROUTER_MODEL", "google/gemma-4-31b-it"
    )
    openrouter_base_url: str = os.getenv(
        "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
    )
    openrouter_input_cost_per_million: float = float(
        os.getenv("OPENROUTER_INPUT_COST_PER_MILLION", "0.20")
    )
    openrouter_output_cost_per_million: float = float(
        os.getenv("OPENROUTER_OUTPUT_COST_PER_MILLION", "0.40")
    )
    judge_enabled: bool = (
        os.getenv("JUDGE_ENABLED", "true").lower() == "true"
    )
    judge_model: str = os.getenv("JUDGE_MODEL", "qwen/qwen3.8-27b")
    judge_reasoning_effort: str = os.getenv("JUDGE_REASONING_EFFORT", "low")
    judge_input_cost_per_million: float = float(
        os.getenv("JUDGE_INPUT_COST_PER_MILLION", "0.06")
    )
    judge_output_cost_per_million: float = float(
        os.getenv("JUDGE_OUTPUT_COST_PER_MILLION", "1.96")
    )
    openrouter_data_processing_approved: bool = (
        os.getenv("OPENROUTER_DATA_PROCESSING_APPROVED", "false").lower()
        == "true"
    )
    openrouter_timeout_seconds: float = float(
        os.getenv("OPENROUTER_TIMEOUT_SECONDS", "120")
    )
    verification_mode: str = os.getenv(
        "VERIFICATION_MODE", "BATCHED_SINGLE_READ"
    ).upper()
    max_upload_size_bytes: int = int(
        os.getenv("MAX_UPLOAD_SIZE_MB", "20")
    ) * 1024 * 1024
    max_document_pages: int = int(os.getenv("MAX_DOCUMENT_PAGES", "75"))
    max_image_pixels: int = int(os.getenv("MAX_IMAGE_PIXELS", "40000000"))
    local_data_dir: Path = Path(
        os.getenv("LOCAL_DATA_DIR", str(BACKEND_ROOT / "local_data"))
    ).resolve()


settings = Settings()

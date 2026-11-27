from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite+aiosqlite:///./soundverse.db"
    STORAGE_DIR: str = "./storage"
    BASE_URL: str = "http://127.0.0.1:8000"
    SECRET_KEY: str = "super-secret-signing-key-change-me"
    FAL_KEY: str = ""
    REPLICATE_API_TOKEN: str = ""

    class Config:
        env_file = ".env"

settings = Settings()

PLANS = {
    "sandbox": {
        "name": "Sandbox",
        "monthly_allowance": 0,
        "test_only": True,
        "parallel_limit": 1,
        "req_per_hour": 60,
        "req_per_day": 500,
        "licenses": ["royalty_free"],
        "allow_overage": False,
    },
    "starter": {
        "name": "Starter",
        "monthly_allowance": 200,
        "test_only": False,
        "parallel_limit": 3,
        "req_per_hour": 300,
        "req_per_day": 3000,
        "licenses": ["royalty_free", "sync"],
        "allow_overage": False,
    },
    "growth": {
        "name": "Growth",
        "monthly_allowance": 2000,
        "test_only": False,
        "parallel_limit": 10,
        "req_per_hour": 2000,
        "req_per_day": 30000,
        "licenses": ["royalty_free", "sync", "full_ownership"],
        "allow_overage": True,
    },
}

LICENSE_COSTS = {
    "royalty_free": 1,
    "sync": 6,
    "full_ownership": 14,
}
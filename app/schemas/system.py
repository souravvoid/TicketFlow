from pydantic import BaseModel


class HealthOut(BaseModel):
    status: str
    version: str = "0.1.0"


class ReadyOut(BaseModel):
    status: str
    database: str
    redis: str

from datetime import datetime, timezone, timedelta
from typing import Literal, Optional, Union
from uuid import UUID, uuid4
from pydantic import BaseModel, Field, AwareDatetime, FiniteFloat, model_validator


class Observation(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    source: str = Field(min_length=1, max_length=64)
    timestamp: AwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    kind: Literal['sensor', 'gps', 'ocr', 'transition', 'audit']
    simulated: bool = True
    payload: dict

    @model_validator(mode='after')
    def valid_time(self):
        if self.timestamp > datetime.now(timezone.utc) + timedelta(seconds=30):
            raise ValueError('Source timestamp is in the future')
        self.timestamp = self.timestamp.astimezone(timezone.utc)
        return self


class SensorReading(BaseModel):
    model: str
    value: Optional[Union[FiniteFloat, bool]] = None
    unit: str = ''
    connected: bool = True
    quality: Literal['valid', 'uncertain', 'invalid'] = 'valid'
    errors: int = Field(default=0, ge=0)
    timeouts: int = Field(default=0, ge=0)


class Position(BaseModel):
    latitude: Optional[float] = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    speed: float = Field(default=0, ge=0, allow_inf_nan=False)
    heading: float = Field(default=0, ge=0, lt=360, allow_inf_nan=False)
    accuracy: float = Field(default=0, ge=0, allow_inf_nan=False)
    satellites: int = Field(default=0, ge=0)
    connected: bool = True

    @model_validator(mode='after')
    def connected_coordinates(self):
        if self.connected and (self.latitude is None or self.longitude is None):
            raise ValueError('Connected position requires coordinates')
        return self


class CaptureRequest(BaseModel):
    request_id: UUID = Field(default_factory=uuid4)
    camera_id: str = Field(default='SIM-CAMERA', min_length=1, max_length=64)
    fail_recognition: bool = False


class OCRResult(BaseModel):
    checksum: str = Field(pattern=r'^[0-9a-f]{64}$')
    container_number: Optional[str] = Field(default=None, max_length=32)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)

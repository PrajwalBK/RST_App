from __future__ import annotations
from pathlib import Path
from typing import Dict, List, Literal, Optional

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RST_", env_file=".env", extra="ignore")
    environment: Literal["development", "simulation", "staging", "production"] = "simulation"
    rst_id: str = Field(default="RST-SIM-01", min_length=1, max_length=64)
    database_url: SecretStr
    api_token: SecretStr
    data_dir: Path = Path("data")
    log_dir: Path = Path("logs/api")
    minimum_free_bytes: int = Field(default=1_073_741_824, ge=0)
    hardware_enabled: bool = False
    admin_token: Optional[SecretStr] = None
    simulator_enabled: bool = False
    camera_mode: Literal['simulation', 'rtsp'] = 'simulation'
    camera_urls: Dict[str, SecretStr] = Field(default_factory=dict)
    ffmpeg_executable: str = 'ffmpeg'
    camera_timeout_seconds: float = Field(default=15, ge=1, le=60)
    ocr_engine_enabled: bool = False
    ocr_models_dir: Path = Path("models")
    sig200_endpoint: str = ''
    sig200_port: int = Field(default=1, ge=1, le=4)
    sig200_username: str = ''
    sig200_password: SecretStr = SecretStr('')
    # Explicit commissioning values: raw process value * scale = millimetres.
    uc30_scale_mm: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    uc30_expected_scale_byte: Optional[int] = Field(default=None, ge=-128, le=127)
    # UC30 Ultrasonic Distance Hysteresis thresholds for PICK / DROP when no IME12 twistlock sensor is used.
    pick_distance_mm: int = Field(default=800, ge=350, le=3000)
    drop_distance_mm: int = Field(default=1800, ge=500, le=3400)
    # SIG200 Logic Editor outputs, explicitly mapped during commissioning (optional if using UC30-only mode).
    sig200_evidence_offsets: Dict[str, int] = Field(default_factory=dict)
    pick_load_kg: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    drop_load_kg: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    rtk_endpoint: str = ''
    rtk_max_age_seconds: float = Field(default=2, gt=0, le=30)
    rtk_max_accuracy_m: float = Field(default=0.05, gt=0, allow_inf_nan=False)
    inclinometer_can_interface: str = ''
    inclinometer_node_id: int = Field(default=10, ge=1, le=127)
    tier1_altitude_m: Optional[float] = Field(default=None, allow_inf_nan=False)
    tier_height_m: float = Field(default=2.70, gt=1.5, le=4.0, allow_inf_nan=False)
    max_tier: int = Field(default=5, ge=1, le=8)
    inclinometer_tier_angles_deg: List[float] = Field(default_factory=lambda: [12.0, 22.0, 32.0, 42.0])
    automatic_capture_enabled: bool = False
    top_camera_ids: List[str] = Field(default_factory=lambda: ['top-left', 'top-right'])
    side_camera_ids: List[str] = Field(default_factory=lambda: ['side-left', 'side-right'])
    approach_distances_mm: List[int] = Field(default_factory=lambda: [1500, 1100, 700])
    approach_rearm_mm: int = 1800
    approach_expiry_seconds: float = Field(default=45, gt=0, le=300)
    poll_interval: float = Field(default=2, ge=0.2, le=60)
    device_poll_interval: float = Field(default=0.2, ge=0.1, le=5)
    freshness_seconds: float = Field(default=10, ge=1, le=300)
    sync_endpoint: str = ''
    sync_token: SecretStr = SecretStr('')
    sync_auth_url: str = ''
    sync_username: str = ''
    sync_password: SecretStr = SecretStr('')
    heartbeat_endpoint: str = ''
    heartbeat_interval_seconds: float = Field(default=60, ge=5, le=600)
    device_id: str = 'EDGE-STACKER-01'
    sensor_id: str = 'US-STACKER-01'
    state_debounce_seconds: float = Field(default=2, ge=0, le=60)
    simulated_pick_load: float = Field(default=1000, gt=0)
    simulated_drop_load: float = Field(default=100, ge=0)

    @model_validator(mode="after")
    def validate_deployment(self):
        token = self.api_token.get_secret_value()
        if len(token) < 32 or "CHANGE_ME" in token:
            raise ValueError("Set a unique API token of at least 32 characters")
        url = self.database_url.get_secret_value()
        if not url.startswith("postgresql+psycopg://"):
            if self.environment != "development" or not url.startswith("sqlite"):
                raise ValueError("PostgreSQL with psycopg is required outside development tests")
        if self.hardware_enabled:
            raise ValueError("Hardware adapters are not commissioned; hardware must remain disabled")
        if self.camera_mode == 'rtsp':
            if not self.camera_urls or any(not url.get_secret_value().startswith(('rtsp://', 'rtsps://')) for url in self.camera_urls.values()):
                raise ValueError('RTSP mode requires camera URLs')
            if self.simulator_enabled:
                raise ValueError('Disable simulated machine events when testing real cameras')
        for endpoint in (self.sig200_endpoint, self.heartbeat_endpoint):
            if endpoint and not endpoint.startswith(('http://', 'https://')):
                raise ValueError('Device endpoints must use HTTP or HTTPS')
        if self.rtk_endpoint and not self.rtk_endpoint.startswith(('http://', 'https://', 'serial://')):
            raise ValueError('RTK endpoint must use HTTP, HTTPS, or serial://')
        if self.sig200_endpoint:
            if self.simulator_enabled or (self.camera_mode != 'rtsp' and self.environment != 'development'):
                raise ValueError('Live SIG200 requires RTSP mode and simulator disabled')
            if self.uc30_scale_mm is None or self.uc30_expected_scale_byte is None:
                raise ValueError('Set UC30 scale and expected scale byte from IODD and measured commissioning readings')
        if self.rtk_endpoint and self.simulator_enabled:
            raise ValueError('Live RTK cannot be mixed with simulated machine events')
        if self.sig200_evidence_offsets:
            offsets = self.sig200_evidence_offsets
            if not self.sig200_endpoint or set(offsets) != {'locked', 'load_kg', 'valid'} or any(x < 0 for x in offsets.values()) or len(set(offsets.values())) != 3:
                raise ValueError('Map distinct SIG200 logic outputs for locked, load_kg and valid')
            if self.pick_load_kg is None or self.drop_load_kg is None or self.drop_load_kg >= self.pick_load_kg:
                raise ValueError('Explicit physical load thresholds are required')
        if self.automatic_capture_enabled:
            cameras = self.top_camera_ids + self.side_camera_ids
            if len(self.top_camera_ids) < 1 or len(set(cameras)) != len(cameras):
                raise ValueError('Automatic captures require at least one distinct top camera')
            if self.camera_mode == 'rtsp' and not set(cameras).issubset(self.camera_urls):
                raise ValueError('Configure RTSP URLs for all configured automatic capture cameras')
            if not self.simulator_enabled and not self.sig200_endpoint:
                raise ValueError('Automatic capture requires SIG200 or explicit simulation')
        if self.pick_distance_mm >= self.drop_distance_mm:
            raise ValueError('UC30 pick_distance_mm must be strictly less than drop_distance_mm for hysteresis')
        distances = self.approach_distances_mm
        if not distances or distances != sorted(set(distances), reverse=True) or not all(350 < x < 3400 for x in distances):
            raise ValueError('Capture distances must be unique descending millimetres within UC30 operating range')
        if not max(distances) < self.approach_rearm_mm <= 3400:
            raise ValueError('Rearm distance must exceed all capture distances and stay within sensor range')
        if self.admin_token and (len(self.admin_token.get_secret_value()) < 32 or self.admin_token == self.api_token):
            raise ValueError('Admin token must be independent and at least 32 characters')
        if self.sync_endpoint and not self.sync_endpoint.startswith('https://'):
            raise ValueError('Synchronization requires HTTPS')
        has_sync_creds = bool(self.sync_token.get_secret_value()) or bool(self.sync_username and self.sync_password.get_secret_value())
        if self.sync_endpoint and not has_sync_creds:
            raise ValueError('Synchronization requires credentials')
        if self.simulated_drop_load >= self.simulated_pick_load:
            raise ValueError('Drop threshold must be below pick threshold for hysteresis')
        if self.environment in {"production", "staging"}:
            raise ValueError("Deployment is blocked until hardware, security and recovery acceptance gates pass")
        return self

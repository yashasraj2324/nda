"""Per-brand tone, allowed actions and languages from config/brands.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from app.contracts import Action, Language

BRANDS_FILE = Path(__file__).resolve().parents[2] / "config" / "brands.yaml"


class BrandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tone: str = "neutral"
    allowed_actions: list[Action] = list(Action)
    languages: list[Language] = [Language.EN]


class Brands:
    def __init__(self, path: Path = BRANDS_FILE) -> None:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        self._default = BrandConfig.model_validate(data["default"])
        self._brands = {
            name: BrandConfig.model_validate({**data["default"], **(overrides or {})})
            for name, overrides in data.get("brands", {}).items()}

    def get(self, brand: str) -> BrandConfig:
        return self._brands.get(brand, self._default)

import json
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ROOT = Path(__file__).resolve().parents[2]
VERSION = "transfers.v1"
DEMO_PATH = ROOT / "samples" / "demo" / f"{VERSION}.json"
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_]*$")]


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Code
    title: Text
    definition: Text


class Entity(Entry):
    hypothesis: Text
    question: Text


class Subcategory(Entry):
    include: Text
    exclude: Text
    entities: list[Entity] = Field(min_length=1)


class Category(Entry):
    subcategories: list[Subcategory] = Field(min_length=1)


class Taxonomy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^transfers\.v[1-9][0-9]*$")
    locale: Literal["ru"]
    categories: list[Category] = Field(min_length=1)

    def entries(self):
        for category in self.categories:
            for sub in category.subcategories:
                for entity in sub.entities:
                    key = f"{category.id}/{sub.id}/{entity.id}"
                    yield key, category, sub, entity

    @model_validator(mode="after")
    def unique_keys(self):
        keys = [key for key, *_ in self.entries()]
        if len(set(keys)) != 7 or len(keys) != 7:
            raise ValueError("invalid_taxonomy_keys")
        return self

    def checksum(self) -> str:
        data = json.dumps(self.model_dump(), ensure_ascii=False, sort_keys=True)
        return sha256(data.encode()).hexdigest()


def read_taxonomy() -> Taxonomy:
    taxonomy = Taxonomy.model_validate_json((ROOT / "taxonomy" / f"{VERSION}.json").read_bytes())
    if taxonomy.version != VERSION:
        raise ValueError("taxonomy_version_mismatch")
    return taxonomy


def demo_examples() -> list[dict]:
    data = json.loads(DEMO_PATH.read_bytes())
    if data["purpose"] != "synthetic_demo_only":
        raise ValueError("invalid_dataset")
    return data["examples"]

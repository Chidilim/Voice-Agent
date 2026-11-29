"""Read-through adapter: replace this module when a warehouse API is available."""
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Fruit = Literal['apples', 'bananas', 'durians']


class InventoryQuery(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    fruit: Literal['apples', 'bananas', 'durians', 'all']


class StockItem(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    fruit: Fruit
    quantity: int = Field(ge=0)


class InventoryFile(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    company: Literal['FrUIT DISTRUBITION']
    unit: Literal['individual fruits']
    demo: Literal[True]
    items: list[StockItem] = Field(min_length=3, max_length=3)

    @model_validator(mode='after')
    def unique_fruits(self):
        if len({item.fruit for item in self.items}) != 3:
            raise ValueError('Every fruit must appear once')
        return self


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


async def read_inventory(path: Path, arguments: dict) -> dict:
    query = InventoryQuery.model_validate(arguments)
    data = InventoryFile.model_validate(json.loads(await asyncio.to_thread(path.read_text)))
    result = data.model_dump()
    result['items'] = [item for item in result['items'] if query.fruit == 'all' or item['fruit'] == query.fruit]
    result['checkedAt'] = now()
    return result

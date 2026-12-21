"""Authenticated internal DTOs for shared shift templates; never order data."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


Clock = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class SharedShiftTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Name
    start_time: Clock
    end_time: Clock
    end_day_offset: Literal[0, 1]

    @model_validator(mode="after")
    def validate_window(self):
        sh, sm = map(int, self.start_time.split(":"))
        eh, em = map(int, self.end_time.split(":"))
        duration = (eh - sh) * 60 + em - sm + self.end_day_offset * 1440
        if not (0 < duration <= 1440 and duration % 30 == 0):
            raise ValueError("時段應大於零、不超過 24 小時，並以 0.5 小時為單位。")
        return self


class SharedShiftTemplateList(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    templates: list[SharedShiftTemplate] = Field(max_length=30)

    @model_validator(mode="after")
    def validate_names(self):
        if len({item.name.casefold() for item in self.templates}) != len(self.templates):
            raise ValueError("模板名稱不可重複。")
        return self


class SharedShiftTemplatesView(SharedShiftTemplateList):
    version: int = Field(ge=0)
    can_manage: bool


class SaveSharedShiftTemplates(SharedShiftTemplateList):
    expected_version: int = Field(ge=0)

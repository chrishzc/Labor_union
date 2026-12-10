from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, Field, PlainSerializer

T = TypeVar("T")

ExactNtd = Annotated[int, PlainSerializer(
    lambda amount: amount if abs(amount) <= 9_007_199_254_740_991 else str(amount),
    return_type=int | Annotated[str, Field(pattern=r"^-?[0-9]+$")], when_used="json",
)]

class BaseResponse(BaseModel, Generic[T]):
    success: bool = True
    message: str = "Success"
    data: T | None = None
    error: str | None = None

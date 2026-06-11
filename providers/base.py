from pydantic import BaseModel

class ProviderResponse(BaseModel):
    text: str
    input_tokens: int
    output_tokens: int

class BaseProvider:
    def complete(
        self,
        system: str,
        user: str,
        model: str,
        max_tokens: int,
    ) -> ProviderResponse:
        """Call the provider to get completion text and token metrics."""
        raise NotImplementedError

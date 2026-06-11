import anthropic
from providers.base import BaseProvider, ProviderResponse

class AnthropicProvider(BaseProvider):
    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("Anthropic API key is required but not provided.")
        self.client = anthropic.Anthropic(api_key=api_key)

    def complete(
        self,
        system: str,
        user: str,
        model: str,
        max_tokens: int,
    ) -> ProviderResponse:
        try:
            response = self.client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            text = response.content[0].text
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens
            
            return ProviderResponse(
                text=text,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        except Exception as exc:
            raise RuntimeError(f"Anthropic call failed: {exc}") from exc

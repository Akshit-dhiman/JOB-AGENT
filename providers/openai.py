import httpx
from providers.base import BaseProvider, ProviderResponse

class OpenAIProvider(BaseProvider):
    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("OpenAI API key is required but not provided.")
        self.api_key = api_key

    def complete(
        self,
        system: str,
        user: str,
        model: str,
        max_tokens: int,
    ) -> ProviderResponse:
        url = "https://api.openai.com/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        messages = []
        if system.strip():
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})

        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens
        }

        try:
            response = httpx.post(url, json=payload, headers=headers, timeout=60.0)
            response.raise_for_status()
            data = response.json()
            
            text = data["choices"][0]["message"]["content"]
            input_tokens = data.get("usage", {}).get("prompt_tokens", 0)
            output_tokens = data.get("usage", {}).get("completion_tokens", 0)
            
            return ProviderResponse(
                text=text,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        except Exception as exc:
            raise RuntimeError(f"OpenAI call failed: {exc}") from exc

from datetime import date
from pathlib import Path
from tqdm import tqdm
from loguru import logger

from ai_content_pipeline.llm.api_keys import api_keys
from ai_content_pipeline.llm.utils.response import decode_json_from_message
from ai_content_pipeline.domain.types import Platform
from ai_content_pipeline.llm.routing.model_router import ModelRouter
from ai_content_pipeline.llm.utils.utils import prepare_prompts
from ai_content_pipeline.domain.types import ProfileInput, PromptItem


_RETRY_FEEDBACK = (
    "\n\nA reviewer rejected the previous answer to this request for this "
    "reason; fix it while keeping every other instruction:\n{feedback}"
)


class BaseLLM:
    def __init__(
        self,
        prompts: list[PromptItem],
        previous_storyline: str,
        platform_name: Platform,
        model_router: ModelRouter,
        week_start: date,
    ):
        self.prompts = prompts
        self.previous_storyline = previous_storyline
        self.platform_name = platform_name
        self.model_router = model_router
        self.week_start = week_start
        # Set by `generate_with_retries` after the AI reviewer rejected an
        # attempt: appended to the last prompt so the next one fixes it.
        self.retry_feedback: str | None = None

    def generate_dict_from_prompts(self) -> dict:
        prompt_items: list[PromptItem] = prepare_prompts(
            prompts=self.prompts,
            previous_storyline=self.previous_storyline,
            week_start=self.week_start,
        )
        cache: dict[str, str] = {}
        last_reply: str = ""

        for index, prompt_item in enumerate(
            tqdm(prompt_items, desc="Generating text with AI", total=len(prompt_items))
        ):
            prompt_item.replace_prompt_placeholders(cache=cache)
            if self.retry_feedback and index == len(prompt_items) - 1:
                # After the placeholders: feedback may contain braces.
                prompt_item.prompt += _RETRY_FEEDBACK.format(
                    feedback=self.retry_feedback
                )

            assistant_reply = self.model_router.get_response(prompt_item=prompt_item)
            logger.info("Assistant reply: {}", assistant_reply)

            if prompt_item.cache_key:
                cache[prompt_item.cache_key] = assistant_reply
            last_reply = assistant_reply

        return decode_json_from_message(message=last_reply)

    def generate_simple_text(self, prompt: str) -> str:
        # TODO: Do we really need all of this info for a simple text generation?
        prompt_item = PromptItem(
            system_prompt="You are a helpful assistant for {day} storyline summaries.",
            prompt=prompt,
            output_as_json=False,
            cache_key="storyline_summary",
            is_sensitive_content=False,
        )
        prompt_item.system_prompt = prompt_item.system_prompt.replace(
            "{day}", "storyline"
        )

        response = self.model_router.get_response(prompt_item=prompt_item)
        return response.strip()


if __name__ == "__main__":
    # Example usage: Replace with your actual paths and values
    prompt_path = Path(
        # r"C:\Users\Usuario\source\repos\shared-with-haru\el-xurrer\resources\laura_vigne\meta\inputs\laura_vigne.json"
        "/home/moises/repos/gg2/el-xurrer/resources/laura_vigne/meta/inputs/laura_vigne.json"
        # "/home/yoncarlosmaria/Desktop/repos/el-xurrer/resources/laura_vigne/meta/inputs/laura_vigne.json"
    )  # Update to a valid prompt JSON file path
    storyline = "Once upon a time..."
    platform = Platform.META  # Update to the desired platform

    openrouter_api_keys: list[str] = api_keys.extract_openrouter_keys()
    deepseek_api_key: str = api_keys.extract_deepseek_key()

    router = ModelRouter(
        free_provider_keys={"openrouter": openrouter_api_keys},
        deepseek_api_key=deepseek_api_key,
    )
    # None means scan all available models
    router.initialize_model_classifiers(models_to_scan=None)

    llm = BaseLLM(
        prompts=ProfileInput.model_validate_json(
            prompt_path.read_text(encoding="utf-8")
        ).prompts,
        previous_storyline=storyline,
        platform_name=platform,
        model_router=router,
        week_start=date.today(),
    )
    result = llm.generate_dict_from_prompts()
    print("Generated result:", result)

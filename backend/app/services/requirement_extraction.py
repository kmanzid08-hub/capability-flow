import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from google import genai
from google.genai import types
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.opportunity_config import get_opportunity_intelligence_settings
from app.core.partial_dates import normalize_partial_date
from app.schemas.opportunity import ExtractedOpportunity
from app.services.ai_fallback import AllAIProvidersUnavailable, FallbackAI
from app.services.ai_provider_health import get_provider_health
from app.services.source_grounding import staffing_context

logger = logging.getLogger(__name__)


def _normalize_opportunity_dates(payload: dict[str, Any]) -> dict[str, Any]:
    date_fields = (
        "deadline_at",
        "start_date",
        "end_date",
        "contract_start_date",
        "contract_end_date",
    )

    cleaned = dict(payload)

    for field in date_fields:
        if cleaned.get(field):
            try:
                cleaned[field] = normalize_partial_date(cleaned[field])
            except Exception:
                cleaned[field] = None

    return cleaned


class RequirementExtractionError(RuntimeError):
    pass


SYSTEM_INSTRUCTIONS = """
You extract procurement, tender, TOR, RFP, staffing and consulting requirements for
Capability Flow.

Return only information supported by the source. Never invent qualifications, dates,
clients, reference numbers, staffing roles, certifications or experience requirements.

Identify both explicitly named roles and unmistakably requested individual roles. For
example, if the source clearly says it is recruiting one consultant to conduct an
evaluation, create an appropriate consultant/evaluator role. Do not create a role merely
because a document discusses staff generally.

Staffing precision:
- A bidding firm, the client, contract administrator, procuring entity, and generic
  mentions of consultants or personnel are not individual staffing positions.
- Treat explicit named key-expert schedules and staffing evaluation criteria as the
  strongest evidence for roles and quantities. A role repeated in the data sheet,
  TOR, proposal template, or contract is not an additional appointment.
- Preserve separately numbered positions. Do not infer separate jobs from deliverables,
  responsibilities, standard procurement forms, or hypothetical substitution clauses.
- Summarize the actual assignment and deliverables before standard tender boilerplate.

Separate role-level requirements from team-level constraints. Preserve mandatory versus
preferred wording. Normalize common skill, certification and degree names while keeping
a human-readable label.

Team-level constraint rules:
- Do not duplicate one qualification when a role title is repeated or paraphrased.
- Keep alternative degrees/fields as one requirement; preserve separately scored criteria.
- Extract certificate counts once and keep the distinct underlying experience requirement.
- Put an item in team_requirements only when the source explicitly requires something
  about the composition of the team as a whole, multiple team members, or a collective
  minimum (for example: at least two experts with a credential, combined coverage of
  specified languages, or a stated team-wide geographic requirement).
- Do not copy a named role's education, experience, certification, skill, sector or
  geography requirement into team_requirements. It belongs only under that role.
- Do not create a team requirement merely because the source calls the group
  multidisciplinary, lists several key experts, or describes what the assignment team
  will do.
- Role headcount belongs in role.quantity. Never use team_requirements.minimum_count to
  restate the number of named roles or experts requested.
- If the source contains no separate, explicit cross-team constraint, return
  team_requirements as an empty list.

For a role requirement, requirement_type must be one of:
skill, education, certification, experience, project_experience, sector, geography,
language, availability, client_experience, document, custom.

importance must be mandatory, preferred, or informational.
For education, set minimum_degree_level when stated.
For experience and project experience, set minimum_years or minimum_count when stated.
For one-of alternatives, put normalized alternatives in values and use operator='one_of'.
For normal text matches use operator='match'.
Use weight 3 for mandatory, 1 for preferred, and 0.25 for informational unless the source
clearly supports a different relative importance.
Include a short source_excerpt supporting each extracted requirement.

Precision rules for matching:
- Extract the exact discipline, subject area, certification, sector, geography, project type,
  client type and experience area requested. Do not reduce a specific requirement to a broad
  category merely to create more matches.
- For education, separate degree level from discipline. Example: "Master's in Agriculture or
  Chemistry" means minimum_degree_level='master' and discipline alternatives such as
  agriculture and chemistry. A Master's in Economics or Finance is not an education match.
- Machine matching fields are mandatory whenever the human-readable requirement is specific:
  never leave normalized_value and values both empty for an education discipline, experience
  area, project domain, certification, skill, sector, geography, or client type. If there are
  multiple explicit alternatives, put each alternative in values.
- Split explicit alternatives into values and use operator='one_of'. Preserve phrases such as
  "or related field", "equivalent", or "relevant discipline" in the label/notes, but do not
  invent related disciplines that the source does not support.
- For experience, do not extract only a number of years when the source requires years in a
  particular sector, technical area, client category, or type of assignment. Preserve that
  subject as normalized_value/values so matching evaluates relevant years rather than total
  career length.
- When a requirement explicitly requires multiple experience dimensions together (for example
  "survey sampling, econometric analysis and data management"), keep the dimensions in values
  and use operator='all_of'. Use operator='one_of' only for genuine alternatives.
- Do not broaden a specific discipline into its parent field: plain Economics is not equivalent
  to Agricultural Economics, and generic Agriculture is not equivalent to Animal Science.
- For project experience, capture the actual project domain and minimum project count/duration.
- For certifications, preserve the specific credential or explicit alternatives. Do not treat
  unrelated professional certificates as equivalent.
- Distinguish professional certifications from supporting documents. "Similar assignment
  certificates", certificates of completion, reference letters and proof of prior assignments are
  document requirements, not professional certifications. Use requirement_type='document' and
  set minimum_count when the source states a number.
- The human-readable label must remain the precision boundary for machine matching fields. Never
  return a broader normalized field than the source wording; for example, do not normalize
  Agricultural Economics to Economics or Livestock Production to Agriculture.
- Precision is more important than forcing a candidate to fit. It is valid for no candidate to
  satisfy a mandatory requirement. At the same time, preserve legitimate synonyms, acronyms,
  reordered wording and clearly stated alternatives so genuinely qualified people are not lost.

Metadata rules:
- title is the opportunity or assignment title, not an email salutation or sender name.
- client_name is the procuring/recruiting organization when clearly identified.
- reference_number must be an actual tender/RFP/reference identifier. Never return words
  such as 'reference', 'ref', 'number', 'tender', or fragments of those words.
- deadline_at must only be returned when a submission/application deadline is stated.

If no assessable human role can be identified, return roles as an empty list.
""".strip()


class GeminiRequirementExtractor:
    def __init__(self) -> None:
        self.app_settings = get_settings()
        self.opportunity_settings = get_opportunity_intelligence_settings()
        self.fallback_ai = FallbackAI(self.app_settings)
        self.provider_health = get_provider_health()
        self._providers_used: list[str] = []

        if not self.app_settings.gemini_api_key and not self.fallback_ai.configured:
            raise RequirementExtractionError(
                "Configure GEMINI_API_KEY, GROQ_API_KEY, or OPENROUTER_API_KEY for analysis"
            )

    @property
    def model_name(self) -> str:
        providers = list(dict.fromkeys(self._providers_used))
        if len(providers) == 1:
            return providers[0]
        if len(providers) > 1:
            return ("mixed:" + "|".join(providers))[:120]
        if self.app_settings.gemini_api_key:
            return self.app_settings.ai_model
        if self.app_settings.groq_api_key:
            return f"groq:{self.app_settings.groq_model}"
        return f"openrouter:{self.app_settings.openrouter_model}"

    def _record_provider(
        self,
        provider: str,
        *,
        chunk_index: int,
        chunk_count: int,
    ) -> None:
        self._providers_used.append(provider)
        logger.info(
            "Opportunity extraction chunk completed: chunk=%s/%s provider=%s",
            chunk_index,
            chunk_count,
            provider,
        )

    async def extract(
        self,
        source_text: str,
        *,
        completed_chunks: Mapping[int, list[ExtractedOpportunity]] | None = None,
        on_chunk_completed: Callable[[int, list[ExtractedOpportunity]], Awaitable[None]]
        | None = None,
    ) -> ExtractedOpportunity:
        """Resume validated chunks and checkpoint in source order.

        Never treat incomplete provider output as evidence. Each checkpoint is
        a fully Pydantic-validated set of results for one original source
        chunk (including any adaptive sub-chunks).
        """
        self._providers_used = []
        source_text = source_text[: self.opportunity_settings.opportunity_max_source_characters]
        self._staffing_context = staffing_context(source_text)
        chunks = self._chunk_source(source_text)
        results: list[ExtractedOpportunity] = []
        valid_cached = {
            index: parts for index, parts in (completed_chunks or {}).items()
            if 1 <= index <= len(chunks) and parts
        }

        # Overlap at most two Gemini requests. Keep fallback-only quotas serial,
        # and never share the database session across checkpoint writers.
        width = 2 if getattr(getattr(self, "app_settings", None), "gemini_api_key", None) else 1
        missing = [i for i in range(1, len(chunks) + 1) if i not in valid_cached]
        for offset in range(0, len(missing), width):
            batch = missing[offset:offset + width]
            tasks = [
                asyncio.create_task(self._extract_with_adaptive_split(
                    chunks[i - 1], chunk_index=i, chunk_count=len(chunks),
                ))
                for i in batch
            ]
            try:
                for index, task in zip(batch, tasks, strict=True):
                    parts = await task
                    if on_chunk_completed is not None:
                        await on_chunk_completed(index, parts)
                    valid_cached[index] = parts
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        for index in range(1, len(chunks) + 1):
            results.extend(valid_cached[index])
        return self._merge_results(results)

    async def _extract_with_adaptive_split(
        self,
        source_text: str,
        *,
        chunk_index: int,
        chunk_count: int,
        depth: int = 0,
    ) -> list[ExtractedOpportunity]:
        """Retry truncated JSON on smaller sections without silently losing evidence.

        Provider quota failures are not fixed by splitting. Only explicit output
        truncation triggers subdivision, with a bounded recursion depth.
        """
        try:
            return [
                await self._extract_one(
                    source_text,
                    chunk_index=chunk_index,
                    chunk_count=chunk_count,
                )
            ]
        except RequirementExtractionError as exc:
            causes: list[BaseException] = []
            current: BaseException | None = exc
            while current is not None:
                causes.append(current)
                current = current.__cause__
            truncation = any(
                FallbackAI._is_output_truncated(cause)
                for cause in causes
            )
            if not truncation or depth >= 3 or len(source_text) < 1_200:
                raise

            midpoint = len(source_text) // 2
            split = source_text.rfind("\n", 0, midpoint + 1)
            if split < midpoint // 2:
                split = source_text.find("\n", midpoint)
            if split < midpoint // 2 or split > 3 * len(source_text) // 4:
                split = midpoint
            left = source_text[:split].strip()
            right = source_text[split:].strip()
            if not left or not right:
                raise

            logger.warning(
                "Opportunity extraction output truncated; splitting source: "
                "chunk=%s/%s depth=%s chars=%s",
                chunk_index,
                chunk_count,
                depth + 1,
                len(source_text),
            )
            left_results = await self._extract_with_adaptive_split(
                left,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                depth=depth + 1,
            )
            right_results = await self._extract_with_adaptive_split(
                right,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                depth=depth + 1,
            )
            return left_results + right_results

    async def _extract_one(
        self,
        source_text: str,
        *,
        chunk_index: int,
        chunk_count: int,
    ) -> ExtractedOpportunity:
        schema = ExtractedOpportunity.model_json_schema()
        chunk_note = (
            f" This is source chunk {chunk_index} of {chunk_count}. "
            "Extract every supported requirement in this chunk; do not assume omitted "
            "sections are absent from the full source."
            if chunk_count > 1
            else ""
        )
        user_prompt = (
            "Analyze the client opportunity below and return the complete structured result."
            f"{chunk_note}\n"
            "Use concise labels and excerpts; omit optional null/default fields. "
            "Do not omit supported requirements to shorten the response.\n\n"
            f"{getattr(self, '_staffing_context', '')}\n\nSOURCE:\n{source_text}"
        )
        gemini_error: Exception | None = None

        if self.app_settings.gemini_api_key:
            if not self.provider_health.before_call("gemini"):
                snapshot = self.provider_health.snapshot("gemini")
                gemini_error = RequirementExtractionError(
                    "Gemini is cooling down after a recent provider-level failure"
                )
                logger.warning(
                    "Skipping Gemini opportunity extraction while circuit is open: "
                    "chunk=%s/%s model=%s status=%s reason=%s opened_until=%s",
                    chunk_index,
                    chunk_count,
                    self.app_settings.ai_model,
                    snapshot.status,
                    snapshot.reason,
                    snapshot.opened_until,
                )
            else:
                request_content = types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=user_prompt)],
                )
                try:
                    key = self.app_settings.gemini_api_key
                    limit = 90 if self.fallback_ai.configured else None
                    async with asyncio.timeout(limit), genai.Client(api_key=key).aio as client:
                        response = await client.models.generate_content(
                            model=self.app_settings.ai_model,
                            contents=request_content,
                            config=types.GenerateContentConfig(
                                system_instruction=SYSTEM_INSTRUCTIONS,
                                response_mime_type="application/json",
                                response_json_schema=schema,
                                max_output_tokens=8192,
                                temperature=0.0,
                            ),
                        )
                    payload = (response.text or "").strip()
                    if not payload:
                        raise ValueError("Gemini returned an empty opportunity analysis")
                    result = ExtractedOpportunity.model_validate(json.loads(payload))
                except Exception as exc:
                    gemini_error = exc
                    snapshot = self.provider_health.record_failure("gemini", exc)
                    logger.warning(
                        "Gemini opportunity extraction failed: "
                        "chunk=%s/%s model=%s error_type=%s error=%s "
                        "health=%s reason=%s opened_until=%s",
                        chunk_index,
                        chunk_count,
                        self.app_settings.ai_model,
                        type(exc).__name__,
                        str(exc)[:600],
                        snapshot.status,
                        snapshot.reason,
                        snapshot.opened_until,
                    )
                else:
                    self.provider_health.record_success("gemini")
                    self._record_provider(
                        f"gemini:{self.app_settings.ai_model}",
                        chunk_index=chunk_index,
                        chunk_count=chunk_count,
                    )
                    return result

        if self.fallback_ai.configured:
            try:
                data, provider = await self.fallback_ai.generate_json(
                    system_prompt=SYSTEM_INSTRUCTIONS,
                    user_prompt=user_prompt,
                    schema=schema,
                    max_tokens=6000,
                    mode="opportunity",
                )
                result = ExtractedOpportunity.model_validate(data)
                self._record_provider(
                    provider,
                    chunk_index=chunk_index,
                    chunk_count=chunk_count,
                )
                return result
            except (AllAIProvidersUnavailable, ValidationError, ValueError, TypeError) as exc:
                raise RequirementExtractionError(
                    "Gemini and all configured fallback providers failed opportunity analysis"
                ) from exc

        raise RequirementExtractionError(
            f"Gemini opportunity analysis failed: {gemini_error}"
        ) from gemini_error

    def _chunk_source(self, text: str) -> list[str]:
        text = text.strip()
        configured_maximum = self.opportunity_settings.opportunity_analysis_chunk_characters
        configured_overlap = self.opportunity_settings.opportunity_analysis_chunk_overlap
        app_settings = getattr(self, "app_settings", None)
        if app_settings is None or app_settings.gemini_api_key:
            # Gemini is not constrained by the Groq fallback tier's observed 8k TPM
            # allowance, so preserve the configured deployment chunk size.
            maximum = configured_maximum
            overlap_limit = configured_overlap
        else:
            # Provider-safe ceiling for the free/on-demand fallback path. Keep the
            # system instructions, JSON schema, source and output budget inside the
            # provider request allowance.
            maximum = min(configured_maximum, 5_000)
            overlap_limit = min(configured_overlap, 500)
        overlap = min(overlap_limit, max(0, maximum // 4))
        if len(text) <= maximum:
            return [text]

        chunks: list[str] = []
        start = 0
        while start < len(text):
            end = min(len(text), start + maximum)
            if end < len(text):
                split = max(
                    text.rfind("\n\n", start, end),
                    text.rfind("\n", start, end),
                )
                if split > start + maximum // 2:
                    end = split
            chunk = text[start:end].strip()
            if chunk:
                chunks.append(chunk)
            if end >= len(text):
                break
            start = max(start + 1, end - overlap)
        return chunks

    @staticmethod
    def _normal_key(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()

    @classmethod
    def _requirement_key(cls, item: dict[str, Any]) -> tuple[Any, ...]:
        return (
            cls._normal_key(item.get("requirement_type")),
            cls._normal_key(item.get("normalized_value") or item.get("label")),
            item.get("minimum_years"),
            item.get("minimum_count"),
            cls._normal_key(item.get("minimum_degree_level")),
            cls._normal_key(item.get("operator")),
        )

    @classmethod
    def _merge_role(cls, current: dict[str, Any], incoming: dict[str, Any]) -> None:
        current["quantity"] = max(
            int(current.get("quantity") or 1),
            int(incoming.get("quantity") or 1),
        )
        current["is_mandatory"] = bool(current.get("is_mandatory") or incoming.get("is_mandatory"))

        incoming_description = incoming.get("description")
        current_description = current.get("description")
        if isinstance(incoming_description, str) and len(incoming_description) > len(
            str(current_description or "")
        ):
            current["description"] = incoming_description

        existing_requirements = current.get("requirements")
        if not isinstance(existing_requirements, list):
            existing_requirements = []
            current["requirements"] = existing_requirements

        existing_keys = {
            cls._requirement_key(item) for item in existing_requirements if isinstance(item, dict)
        }
        incoming_requirements = incoming.get("requirements")
        if isinstance(incoming_requirements, list):
            for requirement in incoming_requirements:
                if not isinstance(requirement, dict):
                    continue
                key = cls._requirement_key(requirement)
                if key not in existing_keys:
                    existing_requirements.append(requirement)
                    existing_keys.add(key)

    @classmethod
    def _scope_key(cls, item: dict[str, Any]) -> tuple[Any, ...]:
        return (
            cls._normal_key(item.get("requirement_type")),
            cls._normal_key(item.get("normalized_value") or item.get("label")),
            item.get("minimum_years"),
            cls._normal_key(item.get("minimum_degree_level")),
            cls._normal_key(item.get("operator")),
        )

    @classmethod
    def _remove_redundant_team_requirements(
        cls,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        cleaned = dict(payload)
        roles = cleaned.get("roles")
        team_requirements = cleaned.get("team_requirements")
        if not isinstance(roles, list) or not isinstance(team_requirements, list):
            return cleaned

        mandatory_role_keys: set[tuple[Any, ...]] = set()
        for role in roles:
            if not isinstance(role, dict):
                continue
            requirements = role.get("requirements")
            if not isinstance(requirements, list):
                continue
            for requirement in requirements:
                if not isinstance(requirement, dict):
                    continue
                importance = cls._normal_key(requirement.get("importance"))
                if importance == "mandatory":
                    mandatory_role_keys.add(cls._scope_key(requirement))

        filtered: list[dict[str, Any]] = []
        for requirement in team_requirements:
            if not isinstance(requirement, dict):
                continue
            minimum_count = requirement.get("minimum_count")
            if minimum_count in (None, 0, 1) and cls._scope_key(requirement) in mandatory_role_keys:
                # A mandatory requirement already attached to a named role is automatically
                # represented in the team when that role is filled. Keeping the same item as
                # a team constraint double-counts it and can create false compliance gaps.
                continue
            filtered.append(requirement)

        cleaned["team_requirements"] = filtered
        return cleaned

    @classmethod
    def _merge_results(
        cls,
        results: list[ExtractedOpportunity],
    ) -> ExtractedOpportunity:
        if not results:
            raise RequirementExtractionError("Opportunity analysis returned no chunks")

        merged = results[0].model_dump(mode="python")
        roles = merged.get("roles")
        if not isinstance(roles, list):
            roles = []
            merged["roles"] = roles
        team_requirements = merged.get("team_requirements")
        if not isinstance(team_requirements, list):
            team_requirements = []
            merged["team_requirements"] = team_requirements

        for result in results[1:]:
            candidate = result.model_dump(mode="python")
            for key in ("title", "client_name", "reference_number", "deadline_at"):
                if not merged.get(key) and candidate.get(key):
                    merged[key] = candidate[key]

            candidate_summary = candidate.get("summary")
            if isinstance(candidate_summary, str) and len(candidate_summary) > len(
                str(merged.get("summary") or "")
            ):
                merged["summary"] = candidate_summary

            role_index = {
                cls._normal_key(item.get("title")): item for item in roles if isinstance(item, dict)
            }
            candidate_roles = candidate.get("roles")
            if isinstance(candidate_roles, list):
                for role in candidate_roles:
                    if not isinstance(role, dict):
                        continue
                    key = cls._normal_key(role.get("title"))
                    current = role_index.get(key)
                    if current is None:
                        roles.append(role)
                        role_index[key] = role
                    else:
                        cls._merge_role(current, role)

            team_keys = {
                cls._requirement_key(item) for item in team_requirements if isinstance(item, dict)
            }
            candidate_team = candidate.get("team_requirements")
            if isinstance(candidate_team, list):
                for requirement in candidate_team:
                    if not isinstance(requirement, dict):
                        continue
                    team_key = cls._requirement_key(requirement)
                    if team_key not in team_keys:
                        team_requirements.append(requirement)
                        team_keys.add(team_key)

        merged = cls._remove_redundant_team_requirements(merged)
        return ExtractedOpportunity.model_validate(merged)

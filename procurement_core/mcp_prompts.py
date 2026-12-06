"""Starter MCP prompts surfaced in Claude.ai, Cowork, Claude Code, and Cursor."""

from __future__ import annotations

from mcp.types import (
    GetPromptRequestParams,
    GetPromptResult,
    ListPromptsResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    TextContent,
)


STARTER_PROMPTS: tuple[Prompt, ...] = (
    Prompt(
        name="find-contracts-for-my-business",
        title="Find contracts matching my business",
        description=(
            "Match open Alberta APC and federal CanadaBuys government tenders to your shop, "
            "trade, or company — using your saved profile or a short description."
        ),
        arguments=[
            PromptArgument(
                name="business_description",
                title="Business or trade description",
                description=(
                    "What your company supplies, builds, or services "
                    "(leave blank to use your saved workspaceAlberta profile)."
                ),
                required=False,
            ),
            PromptArgument(
                name="location",
                title="Location or province",
                description="City or province, e.g. Calgary, Alberta (optional).",
                required=False,
            ),
            PromptArgument(
                name="days",
                title="Closing window (days)",
                description="Closing window in days, e.g. 30 (optional).",
                required=False,
            ),
        ],
    ),
    Prompt(
        name="morning-bid-brief",
        title="Today's morning bid brief",
        description=(
            "Get a concise morning digest of open Alberta and federal government tenders "
            "closing soon, with Buy Canadian flags and official links."
        ),
        arguments=[
            PromptArgument(
                name="focus",
                title="Trade, keywords, or company focus",
                description="Optional trade or keywords (e.g. electrical, structural steel, IT consulting).",
                required=False,
            ),
        ],
    ),
    Prompt(
        name="review-tender-requirements",
        title="Review a tender & build a Requirements Board",
        description=(
            "Inspect a CanadaBuys or Alberta APC tender by reference, run a GO/NO-BID scorecard, "
            "or build an interactive Requirements Board (2 free tender reviews included on sign-in)."
        ),
        arguments=[
            PromptArgument(
                name="reference",
                title="Tender reference",
                description="Posting reference such as AB-2026-07135 or PW-26-00412.",
                required=True,
            ),
        ],
    ),
    Prompt(
        name="victory-garden-pivot-audit",
        title="Run a Victory Garden capability & pivot audit",
        description=(
            "Paste a Canadian shop website or capability summary to find contracts you can bid today, "
            "adjacent defence/infrastructure lanes, and matching industrial grants."
        ),
        arguments=[
            PromptArgument(
                name="website_or_shop",
                title="Website URL or shop description",
                description="Company website (e.g. https://yourshop.ca) or a short summary of capabilities.",
                required=False,
            ),
        ],
    ),
)

_PROMPTS_BY_NAME: dict[str, Prompt] = {prompt.name: prompt for prompt in STARTER_PROMPTS}


def list_mcp_prompts() -> ListPromptsResult:
    """Return the declared starter prompts for MCP ``prompts/list``."""
    return ListPromptsResult(prompts=list(STARTER_PROMPTS))


def get_mcp_prompt(params: GetPromptRequestParams) -> GetPromptResult:
    """Render one starter prompt into a user message for MCP ``prompts/get``."""
    prompt = _PROMPTS_BY_NAME.get(params.name)
    if prompt is None:
        raise ValueError(f"Unknown prompt: {params.name}")
    args = params.arguments or {}

    if params.name == "find-contracts-for-my-business":
        desc = (args.get("business_description") or "").strip()
        loc = (args.get("location") or "").strip()
        days = (args.get("days") or "30").strip() or "30"
        if desc:
            where = f" based in {loc}" if loc else ""
            text = (
                f"Use workspaceAlberta to find open Alberta APC and federal CanadaBuys government contracts "
                f"closing in the next {days} days that fit my business{where}: {desc}. "
                f"Rank the strongest matches, note any Buy Canadian signals, and include closing times and official links."
            )
        else:
            where = f" (focusing on {loc})" if loc else ""
            text = (
                f"Check my saved workspaceAlberta business profile if I have one (or ask me one quick question "
                f"about my trade and province), then find open Alberta and federal government contracts{where} "
                f"closing in the next {days} days with closing times, Buy Canadian flags, and official links."
            )
    elif params.name == "morning-bid-brief":
        focus = (args.get("focus") or "").strip()
        if focus:
            text = (
                f"Run today's workspaceAlberta daily_bid_brief focused on {focus}. "
                f"Highlight urgent deadlines, best-fit notices, Buy Canadian flags, and recommended next actions."
            )
        else:
            text = (
                "Run today's workspaceAlberta daily_bid_brief using my saved business profile if available "
                "(otherwise show the sharpest open Alberta and federal deadlines closing soon and ask what trade I want filtered)."
            )
    elif params.name == "review-tender-requirements":
        ref = (args.get("reference") or "").strip() or "<reference>"
        text = (
            f"Inspect tender {ref} with workspaceAlberta: pull get_opportunity_details first, run bid_no_bid_scorecard "
            f"if I am signed in, and let me know if we should run classify_tender to build the full Requirements Board "
            f"or get_buyer_award_history to check past winners."
        )
    else:
        target = (args.get("website_or_shop") or "").strip()
        if target:
            text = (
                f"Run workspaceAlberta's victory_garden_brief for {target}: show open tenders we can bid right now, "
                f"high-fit defence or infrastructure pivot lanes, and matching Canadian industrial support programs."
            )
        else:
            text = (
                "Ask me for my company website URL or a 1-sentence summary of our equipment and certifications, "
                "then run workspaceAlberta's victory_garden_brief to map immediate tenders, pivot lanes, and grants."
            )

    return GetPromptResult(
        description=prompt.description,
        messages=[PromptMessage(role="user", content=TextContent(type="text", text=text))],
    )

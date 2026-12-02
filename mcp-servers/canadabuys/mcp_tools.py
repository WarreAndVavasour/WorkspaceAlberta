"""MCP Tool definitions for the procurement adapters.

This module declares the public tool surface — names, descriptions, and JSON
input schemas — shared by both MCP adapters (stdio and StreamableHTTP) and
mirrored by the REST ``/tools`` endpoint. It contains no logic: every tool
name here must have a matching async handler in
``procurement_core.service`` and appear in ``service.TOOL_NAMES``, or calls
will fail at dispatch.

Tool groups, in declaration order:

- **Legacy CanadaBuys tools** (``search_contracts``, ``get_contract_details``,
  ``list_upcoming_deadlines``, ``summarize_contracts``, ``refresh_data``):
  federal-only tools kept for backwards compatibility.
- **Business profile tools** (``set_business_profile``,
  ``find_opportunities``, ``get_my_profile``): save and use the owner's
  capability profile for scoring.
- **Unified tools** (``search_opportunities``, ``get_opportunity_details``,
  ``list_deadlines``, ``find_matching_opportunities``, ``daily_bid_brief``):
  the primary surface — CanadaBuys and Alberta APC together.
- **Alberta APC tools** (``search_alberta_opportunities``, etc.):
  Alberta-only variants for targeted provincial work.
- **Sandbox & model tools** (``process_bid_room``, ``classify_tender``,
  ``check_cohere_status``, ``analyze_contract_with_cohere``): E2B bid-room
  processing, TypeSafe Jev requirement classification and optional Cohere
  Command A+ review.
- **Feedback** (``submit_feedback``): a report a person reviews. It does not
  open a pull request or change the server.

When adding a tool: add the ``Tool`` entry here, implement the async handler
in ``procurement_core/service.py``, add the name to ``TOOL_NAMES``, and cover
it in ``tests/``. Keep descriptions user-facing and concrete — they are what
the calling model sees when choosing tools.
"""

from mcp.types import Tool, ToolAnnotations
from procurement_core.agent_contract import PERSISTENT_TOOLS
from procurement_core.auth import PRO_TOOLS, SIGN_IN_TOOLS

# Inline per-request profile: anonymous callers on the shared hosted endpoint
# have no tenant row, so this is how they describe their business without
# overwriting each other's saved file. Overrides the saved profile when passed.
PROFILE_ARG_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "description": (
        "Inline business profile used for this call only. Overrides any saved "
        "profile. On the shared public endpoint without a subscriber key, "
        "this is the way to describe your business."
    ),
    "properties": {
        "company_name": {"type": "string", "description": "Company name"},
        "location": {"type": "string", "description": "Where the business is located, e.g. 'Edmonton, Alberta'"},
        "description": {"type": "string", "description": "What the business does: products, services, capabilities"},
        "capabilities": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional explicit capability keywords; derived from description when omitted",
        },
        "industries": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Optional sector labels for any business. Steel, lumber, aluminum, and "
                "construction still work. So do software, healthcare, energy, mining, "
                "training, or your own wording. Labels rank matches. They do not hide other contracts."
            ),
        },
    },
}


_OPPORTUNITY_RECORD_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "source": {"type": "string"},
        "reference": {"type": "string"},
        "buyer": {"type": "string"},
        "category": {"type": "string"},
        "closing": {"type": "string", "description": "Closing value exactly as the source published it"},
        "closes_at": {
            "type": "string",
            "description": "Closing time as ISO 8601 in Alberta time with UTC offset; empty when unknown",
        },
        "region": {"type": "string"},
        "solicitation": {"type": "string"},
        "unspsc": {"type": "string", "description": "UNSPSC code or codes from the source, when published"},
        "unspsc_description": {"type": "string"},
        "gsin": {"type": "string", "description": "GSIN code from CanadaBuys, when published"},
        "gsin_description": {"type": "string"},
        "trade_agreements": {"type": "string"},
        "procurement_method": {"type": "string"},
        "selection_criteria": {"type": "string"},
        "domestic_policies": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Buy Canadian and domestic-preference flags read from the notice",
        },
    },
}

# Structured payload advertised on the tools that return structured_content.
OPPORTUNITIES_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string"},
        "count": {"type": "integer"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "opportunities": {"type": "array", "items": _OPPORTUNITY_RECORD_SCHEMA},
    },
}

MATCHES_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string"},
        "count": {"type": "integer"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "matches": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    **_OPPORTUNITY_RECORD_SCHEMA["properties"],
                    "score": {"type": "integer"},
                    "days_until": {
                        "type": ["integer", "null"],
                        "description": "Calendar days to the closing date in Alberta time; 0 means it closes today",
                    },
                    "reasons": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
}


# Older and overlapping tools stay callable by name (clients, saved prompts and
# directory reviews still use them) but are not listed in tools/list, so an agent
# picks between about fifteen tools instead of 29. Each one has a listed replacement:
HIDDEN_TOOLS = {
    "search_contracts": "search_opportunities",
    "get_contract_details": "get_opportunity_details",
    "list_upcoming_deadlines": "list_deadlines",
    "summarize_contracts": "daily_bid_brief",
    "find_opportunities": "find_matching_opportunities",
    "find_business_fit": "search_opportunities",
    "search_alberta_opportunities": "search_opportunities",
    "get_alberta_opportunity_details": "get_opportunity_details",
    "list_alberta_deadlines": "list_deadlines",
    "summarize_alberta_opportunities": "daily_bid_brief",
    "find_alberta_opportunities": "find_matching_opportunities",
    "check_cohere_status": "get_server_guide",
    "refresh_data": "search_opportunities",
}


def get_mcp_tools(include_hidden: bool = False) -> list[Tool]:
    """Return the tool list in stable order.

    tools/list, the REST /tools list and the agent card use the listed tools only.
    Pass ``include_hidden=True`` where a hidden tool can still be called, such as
    argument validation for REST calls.
    """
    tools = [
        Tool(
            name="get_server_guide",
            title="Read the WorkspaceAlberta guide",
            description=(
                "Use this when first connecting or when unsure which workspaceAlberta tool fits: "
                "explains what workspaceAlberta does, the search-to-bid-review workflow, handoff fields, "
                "data boundaries and unsupported actions. No model or network call."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        Tool(
            name="search_contracts",
            title="Search federal contracts",
            description="Legacy: federal CanadaBuys only. Filter by keywords or province. Prefer search_opportunities for combined CanadaBuys and Alberta APC results.",
            input_schema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "string",
                        "description": "Search keywords for any sector, such as software, training, steel, healthcare, or logistics"
                    },
                    "province": {
                        "type": "string",
                        "description": "Filter by province (e.g., 'Alberta', 'Ontario', 'Quebec')"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default 10)",
                        "default": 10
                    }
                }
            }
        ),
        Tool(
            name="get_contract_details",
            title="Get federal contract details",
            description="Legacy: federal CanadaBuys details only, by reference or solicitation number. Prefer get_opportunity_details for federal or Alberta APC tenders.",
            input_schema={
                "type": "object",
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Reference or solicitation number"
                    }
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="list_upcoming_deadlines",
            title="List federal contract deadlines",
            description="Legacy: federal CanadaBuys closing deadlines only. Prefer list_deadlines for combined CanadaBuys and Alberta APC results.",
            input_schema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Show contracts closing within N days (default 30)",
                        "default": 30
                    },
                    "province": {
                        "type": "string",
                        "description": "Filter by province"
                    }
                }
            }
        ),
        Tool(
            name="summarize_contracts",
            title="Summarize federal contracts",
            description="Legacy: summarize federal CanadaBuys contracts only. For combined discovery use search_opportunities or daily_bid_brief; this summary excludes Alberta APC.",
            input_schema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="refresh_data",
            title="Refresh federal contract data",
            description="Refresh contract data from CanadaBuys.",
            input_schema={
                "type": "object",
                "properties": {}
            }
        ),
        # ===== Business Profile Tools =====
        Tool(
            name="set_business_profile",
            title="Save my business profile",
            description=(
                "Use this when the user explicitly asks to save or update their company profile "
                "(trade, capabilities, and location) for future government contract matching."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "company_name": {
                        "type": "string",
                        "description": "Your company name"
                    },
                    "location": {
                        "type": "string",
                        "description": "Where you're located (e.g., 'Edmonton, Alberta')"
                    },
                    "description": {
                        "type": "string",
                        "description": "What does your business do? Describe your products, services, and capabilities."
                    }
                },
                "required": ["description"]
            }
        ),
        Tool(
            name="find_opportunities",
            title="Find federal opportunities for my business",
            description="Legacy: rank federal CanadaBuys contracts only against your business profile. Prefer find_matching_opportunities for combined CanadaBuys and Alberta APC matches. Anonymous hosted callers must pass an inline profile.",
            input_schema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Only show contracts closing within N days (default: 60)",
                        "default": 60
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum opportunities to return (default: 15)",
                        "default": 15
                    },
                    "profile": PROFILE_ARG_SCHEMA
                }
            }
        ),
        Tool(
            name="get_my_profile",
            title="View my business profile",
            description=(
                "Use this when the user asks to view their saved business profile or check what "
                "capabilities are currently stored for matching contracts."
            ),
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        ),
        # ===== Unified Procurement Tools =====
        Tool(
            name="search_opportunities",
            title="Search procurement opportunities",
            description=(
                "Use this when the user wants to find open Canadian federal (CanadaBuys) or Alberta "
                "Purchasing Connection (APC) tenders by trade, keyword, province, closing window, or "
                "business description — such as Alberta welding, electrical, HVAC, civil, IT, or supply "
                "contracts. Pass description or profile to rank by a TypeSafe Jev supply-fit classification "
                "(yes, partial, or no) after a commodity-code prefilter; keyword-only searches stay lexical."
            ),
            output_schema=OPPORTUNITIES_OUTPUT_SCHEMA,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "keywords": {
                        "type": "string",
                        "description": "Search words or phrase"
                    },
                    "source": {
                        "type": "string",
                        "description": "all, federal, or alberta",
                        "default": "all"
                    },
                    "province": {
                        "type": "string",
                        "description": "Optional province or delivery region filter"
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional category or sector words. Federal search treats this as free text across the full notice, including UNSPSC and GSIN descriptions. Alberta maps services, goods, and construction to APC codes and still searches other words."
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum combined results (default 20, max 50)",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 50
                    },
                    "days": {
                        "type": "integer",
                        "description": "Only notices closing within this many days (1 to 365). Omit for every open notice.",
                        "minimum": 1,
                        "maximum": 365
                    },
                    "description": {
                        "type": "string",
                        "description": "What the business does, in plain language. When set, fit classification runs before keyword ranking."
                    },
                    "location": {
                        "type": "string",
                        "description": "Where the business works, such as Red Deer, Alberta."
                    },
                    "company_name": {
                        "type": "string",
                        "description": "Optional company name."
                    },
                    "profile": PROFILE_ARG_SCHEMA
                }
            }
        ),
        Tool(
            name="get_opportunity_details",
            title="Get procurement opportunity details",
            description=(
                "Use this when the user has a specific CanadaBuys or Alberta APC tender reference number "
                "(such as AB-2026-03908) and wants full notice details, buyer contact, closing time, "
                "official posting link, UNSPSC/GSIN codes, trade agreements, and Buy Canadian flags."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Reference number, such as AB-2026-03908 or a CanadaBuys reference"
                    }
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="list_deadlines",
            title="List procurement deadlines",
            description=(
                "Use this when the user asks what Canadian federal or Alberta tenders close soon "
                "(for example, Alberta construction or trades tenders closing in the next 7, 14, or 30 days)."
            ),
            output_schema=OPPORTUNITIES_OUTPUT_SCHEMA,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Show opportunities closing within N days (default 30)",
                        "default": 30,
                        "minimum": 1,
                        "maximum": 365
                    },
                    "source": {
                        "type": "string",
                        "description": "all, federal, or alberta",
                        "default": "all"
                    },
                    "province": {
                        "type": "string",
                        "description": "Optional province or delivery region filter"
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional category filter"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum combined results (default 20, max 50)",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 50
                    }
                }
            }
        ),
        Tool(
            name="find_matching_opportunities",
            title="Match procurement opportunities to my business",
            description=(
                "Use this when the user describes their shop, trade, or company capabilities and wants "
                "open CanadaBuys and Alberta APC tenders ranked by best fit across any sector. "
                "Pass an inline `profile` to describe the business per call without saving it. "
                "A description is classified with TypeSafe Jev (yes, partial, or no, and goods supply, "
                "services, training, or subcontract) after a commodity-code prefilter; keyword score "
                "and Buy Canadian bonuses break ties."
            ),
            output_schema=MATCHES_OUTPUT_SCHEMA,
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Only show opportunities closing within N days (default 60)",
                        "default": 60,
                        "minimum": 1,
                        "maximum": 365
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum opportunities to return (default 15, max 30)",
                        "default": 15,
                        "minimum": 1,
                        "maximum": 30
                    },
                    "profile": PROFILE_ARG_SCHEMA
                }
            }
        ),
        Tool(
            name="daily_bid_brief",
            title="Get my daily bid brief",
            description=(
                "Use this when the user wants a free morning bid brief or shortlist combining top-matching "
                "open tenders, upcoming closing deadlines, and Buy Canadian flags across CanadaBuys and "
                "Alberta APC for any business. Pass an inline `profile` to describe the business per call."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Look ahead this many days for matches and deadlines (default 14)",
                        "default": 14,
                        "minimum": 1,
                        "maximum": 365
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum items per section (default 5, max 10)",
                        "default": 5,
                        "minimum": 1,
                        "maximum": 10
                    },
                    "profile": PROFILE_ARG_SCHEMA
                }
            }
        ),
        Tool(
            name="find_business_fit",
            title="Find contracts for a business description",
            description=(
                "Rank open CanadaBuys and Alberta Purchasing Connection notices for a free-text business description. "
                "A commodity-code and term prefilter cuts the catalogues to a short candidate list, then TypeSafe Jev "
                "classifies each notice: could this business supply it (yes, partial, or no) and as which capability "
                "(goods supply, services, training, or subcontract). Yes and partial results are ordered by that "
                "verdict, then by the existing keyword score and Buy Canadian bonus. If Jev is not configured or "
                "rejects the key, keyword ranking is used and the result says so. The description and a short notice "
                "summary are sent to TypeSafe when classification runs. See /privacy. workspaceAlberta does not submit "
                "a bid or decide eligibility."
            ),
            output_schema=OPPORTUNITIES_OUTPUT_SCHEMA,
            input_schema={
                "type": "object",
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "What the business does, in its own words. Example: a bakery in Red Deer that bakes at scale and teaches culinary skills."
                    },
                    "location": {
                        "type": "string",
                        "description": "Where the business works, such as Red Deer, Alberta."
                    },
                    "company_name": {
                        "type": "string",
                        "description": "Optional company name for the heading."
                    },
                    "source": {
                        "type": "string",
                        "description": "all, federal, or alberta",
                        "default": "all"
                    },
                    "province": {
                        "type": "string",
                        "description": "Optional province or delivery region filter"
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional category filter"
                    },
                    "days": {
                        "type": "integer",
                        "description": "Only show notices closing within N days (default 120, max 365)",
                        "default": 120
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default 15, max 50)",
                        "default": 15
                    },
                    "profile": PROFILE_ARG_SCHEMA
                },
                "required": ["description"]
            }
        ),
        # ===== Alberta Purchasing Connection Tools =====
        Tool(
            name="search_alberta_opportunities",
            title="Search Alberta procurement opportunities",
            description="Search Alberta Purchasing Connection opportunities from Alberta public-sector buyers.",
            input_schema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "string",
                        "description": "Search words or phrase"
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional category: services, goods, or construction"
                    },
                    "status": {
                        "type": "string",
                        "description": "APC status code (default OPEN)",
                        "default": "OPEN"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default 10, max 50)",
                        "default": 10
                    }
                }
            }
        ),
        Tool(
            name="get_alberta_opportunity_details",
            title="Get Alberta procurement opportunity details",
            description="Get full Alberta Purchasing Connection details by reference number, such as AB-2026-03908.",
            input_schema={
                "type": "object",
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "APC reference number"
                    }
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="list_alberta_deadlines",
            title="List Alberta procurement deadlines",
            description="List open Alberta Purchasing Connection opportunities closing soon.",
            input_schema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Show opportunities closing within N days (default 30)",
                        "default": 30
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional category: services, goods, or construction"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum results (default 20, max 50)",
                        "default": 20
                    }
                }
            }
        ),
        Tool(
            name="summarize_alberta_opportunities",
            title="Summarize Alberta procurement opportunities",
            description="Summarize current open Alberta Purchasing Connection opportunities by category.",
            input_schema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="find_alberta_opportunities",
            title="Find Alberta opportunities for my business",
            description="Find Alberta Purchasing Connection opportunities that match your business profile. Pass an inline `profile` to describe the business per call.",
            input_schema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Only show opportunities closing within N days (default: 60)",
                        "default": 60
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum opportunities to return (default: 15)",
                        "default": 15
                    },
                    "profile": PROFILE_ARG_SCHEMA
                }
            }
        ),
        Tool(
            name="process_bid_room",
            title="Process bid documents",
            description=(
                "Use this when the user wants an isolated sandbox review of up to 5 tender PDFs and "
                "spreadsheets scored against their business profile (prefer classify_tender for a "
                "clause-by-clause Requirements Board, or analyze_contract_with_cohere for a plain-English "
                "package walkthrough). Sends documents and business context to E2B, and PDF page images "
                "and extracted evidence to Cohere Parse and Command A+ (see /privacy). For Alberta APC "
                "postings, the first call returns a private upload link for files downloaded with the "
                "user's own APC supplier account; call again with upload_token. Returns within 145 seconds "
                "including setup; retry with fewer attachments on timeout (a timeout is not a completed analysis)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "CanadaBuys or Alberta APC reference number"
                    },
                    "business_context": {
                        "type": "string",
                        "description": "Optional company capabilities or bid context. If omitted, the saved business profile is used."
                    },
                    "max_attachments": {
                        "type": "integer",
                        "description": "Maximum procurement files to process (default 5, max 5). Use 0 explicitly for a notice-only review; missing/gated documents do not count as complete coverage.",
                        "default": 5,
                        "minimum": 0,
                        "maximum": 5
                    },
                    "apc_document_urls": {
                        "type": "object",
                        "description": "For APC only: map document IDs from get_opportunity_details to already authorized, publicly accessible HTTPS copies. This tool never signs in to APC, registers supplier interest, subscribes notifications, or accepts authenticated download URLs. Copies are sent to E2B and their contents to Cohere.",
                        "additionalProperties": {"type": "string", "format": "uri"},
                        "maxProperties": 5
                    },
                    "upload_token": {
                        "type": "string",
                        "description": "For APC only: the upload_token from an earlier process_bid_room result. APC releases documents only to the user's own signed-in supplier account, so the first call returns a private upload link; after the user uploads the files they downloaded from APC, call again with this token to process them."
                    },
                    "profile": PROFILE_ARG_SCHEMA
                },
                "required": ["reference"],
                "additionalProperties": False
            }
        ),
        Tool(
            name="classify_tender",
            title="List the bidder requirements in a tender",
            description=(
                "Use this when the user wants every mandatory and rated bidder requirement extracted from "
                "a tender's PDFs into a structured Requirements Board (bid bonds, COR safety, insurance, "
                "key personnel, mandatory site visits, lead times, and page-cited evidence quotes). "
                "Splits tender PDFs (including PDFs inside ZIPs, up to 800 pages and 8,000 clauses) and "
                "classifies each clause and page with TypeSafe AI (api.typesafe.ai), storing nothing "
                "beyond the existing private upload bucket for APC files. CanadaBuys: reads public tender "
                "attachments directly. Alberta APC: the first call returns a private upload link that "
                "expires in 2 hours (shared with process_bid_room without deleting uploads); after the "
                "user uploads files from their APC supplier account, call again with upload_token. "
                "Returns markdown followed by JSON (schema wa.tender_requirements.v1, with closing time "
                "and posting link) within 140 seconds; partial results are labelled and must be verified "
                "against the official posting and amendments."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "CanadaBuys or Alberta APC reference number"
                    },
                    "upload_token": {
                        "type": "string",
                        "description": "For APC only: the upload_token from an earlier classify_tender or process_bid_room result, after the user has uploaded the documents they downloaded from APC."
                    }
                },
                "required": ["reference"],
                "additionalProperties": False
            }
        ),
        Tool(
            name="check_cohere_status",
            title="Check Cohere analysis availability",
            description="Check whether the optional Cohere Command A+ model integration is configured. Does not call the model.",
            input_schema={
                "type": "object",
                "properties": {}
            }
        ),
        Tool(
            name="analyze_contract_with_cohere",
            title="Analyze a contract with Cohere",
            description=(
                "Use this when the user wants a plain-English reading of a whole tender package "
                "(notice plus attachments, amendments first) explaining what the contract is, who can bid, "
                "how offers are evaluated, required submissions by document and page, fit, risks, and next "
                "actions. For Alberta APC, the first call returns a private upload link (APC releases "
                "documents only to the user's supplier account); call again with upload_token. Sends tender "
                "text to Cohere Command A+; reasoning can take several minutes, and a reply cut off by "
                "max_tokens returns an error rather than a partial analysis."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Reference or solicitation number for the tender to analyze"
                    },
                    "business_context": {
                        "type": "string",
                        "description": "Optional company capabilities or bid context. If omitted, the saved business profile is used."
                    },
                    "question": {
                        "type": "string",
                        "description": "Optional specific question to ask about the tender"
                    },
                    "max_tokens": {
                        "type": "integer",
                        "description": "Tokens for reasoning plus the answer (default 50000, min 4000, max 64000)",
                        "default": 50000,
                        "minimum": 4000,
                        "maximum": 64000
                    },
                    "upload_token": {
                        "type": "string",
                        "description": "For APC only: the upload_token from an earlier classify_tender, process_bid_room or analyze_contract_with_cohere result, after the user uploaded the documents."
                    },
                    "profile": PROFILE_ARG_SCHEMA
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="match_industrial_support_programs",
            title="Match industrial and tariff support",
            description=(
                "Use this when a Canadian trade, fabricator, manufacturer, or business asks about "
                "government grants, tariff relief, financing, or Buy Canadian industrial support programs "
                "(such as PrairiesCan Regional Tariff Response, Strategic Response Fund, Canada Strong "
                "Diversification, BDC Pivot to Grow, NRCan First and Last Mile, Critical Minerals "
                "Accelerator, or PSPC Buy Canadian Policy). Read-only catalog; labels Ontario-only streams "
                "so an Alberta firm sees they do not apply, and never applies for funding or decides eligibility."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "What the business does. Any sector, in the business's own words.",
                    },
                    "industry": {
                        "type": "string",
                        "description": "Optional sector label, such as software, healthcare, steel, or critical minerals.",
                    },
                    "location": {
                        "type": "string",
                        "description": "Where the business is located, such as Edmonton, Alberta. Empty assumes Alberta.",
                    },
                    "company_name": {
                        "type": "string",
                        "description": "Optional company name for the heading.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum programs in the applies section (default 12, max 20).",
                        "default": 12,
                        "minimum": 1,
                        "maximum": 20,
                    },
                    "profile": PROFILE_ARG_SCHEMA,
                },
            },
        ),
        # ===== Extension Tools (watchlist + scorecard) =====
        Tool(
            name="watch_opportunity",
            title="Add an opportunity to my watchlist",
            description=(
                "Use this when the user explicitly asks to save or track a specific CanadaBuys or "
                "Alberta APC tender on their persistent watchlist, with an optional estimator note."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Reference number to track"
                    },
                    "note": {
                        "type": "string",
                        "description": "Optional note, e.g. 'waiting on bonding quote'"
                    }
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="list_watchlist",
            title="View my opportunity watchlist",
            description=(
                "Use this when the user asks to view their watched tenders, days remaining before "
                "each deadline, and saved estimator notes."
            ),
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        ),
        Tool(
            name="unwatch_opportunity",
            title="Remove an opportunity from my watchlist",
            description=(
                "Use this when the user explicitly asks to remove a tender from their watchlist "
                "by reference number."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Reference number to stop tracking"
                    }
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="bid_no_bid_scorecard",
            title="Assess whether to bid",
            description=(
                "Use this when the user wants a fast, deterministic go / caution / no-go bid scorecard "
                "for one tender reference, checking profile fit, runway to closing, region match, and "
                "Buy Canadian or domestic-preference flags with no model call."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "CanadaBuys or Alberta APC reference number"
                    }
                },
                "required": ["reference"]
            }
        ),
        Tool(
            name="get_buyer_award_history",
            title="Check historical contract awards",
            description=(
                "Use this when the user asks who won a buyer's past similar government contracts, "
                "disclosed award values (min/median/max CAD), repeat-winner incumbents, or APC "
                "interested-supplier counts. Pass a live tender `reference` to auto-match its buyer and "
                "scope, or search by `buyer`, `keywords`, `unspsc`, `supplier`, or `province`. No LLM call; "
                "historical awards inform pricing and incumbent risk without predicting future awards."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Optional live CanadaBuys or Alberta APC reference number to auto-resolve buyer, UNSPSC, and keywords"
                    },
                    "buyer": {
                        "type": "string",
                        "description": "Buyer or contracting entity name (e.g. 'Public Services and Procurement Canada', 'Alberta Transportation')"
                    },
                    "keywords": {
                        "type": "string",
                        "description": "Scope keywords (e.g. 'structural steel', 'janitorial', 'software')"
                    },
                    "unspsc": {
                        "type": "string",
                        "description": "Optional UNSPSC code or 4-digit prefix"
                    },
                    "gsin": {
                        "type": "string",
                        "description": "Optional CanadaBuys GSIN code"
                    },
                    "supplier": {
                        "type": "string",
                        "description": "Optional winning supplier / competitor name to inspect"
                    },
                    "province": {
                        "type": "string",
                        "description": "Optional province filter (e.g. 'Alberta')"
                    },
                    "source": {
                        "type": "string",
                        "description": "all, federal, or alberta",
                        "default": "all"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum comparable awards to return (default 15, max 40)",
                        "default": 15,
                        "minimum": 1,
                        "maximum": 40
                    }
                }
            }
        ),
        Tool(
            name="victory_garden_brief",
            title="Victory Garden industrial pivot brief",
            description=(
                "Use this when a Canadian shop, fabricator, contractor, or small business shares their "
                "website URL or equipment description and wants a Victory Garden Mobilization Brief: "
                "(1) extracted Shop Asset & Tooling Card, (2) open Core Fit CanadaBuys and Alberta APC "
                "tenders, (3) adjacent defence, marine, Arctic, infrastructure, and energy pivot lanes "
                "judged by TypeSafe Jev, and (4) regulatory gates plus PrairiesCan, BDC, and ISED "
                "retooling programs. Free, no account; never invents certifications or submits bids."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "website_url": {
                        "type": "string",
                        "description": "Public website URL of the Canadian business (e.g. 'https://yourshop.ca')"
                    },
                    "description": {
                        "type": "string",
                        "description": "Optional plain-language description of equipment, idle capacity, or services (can be used alone or alongside website_url)"
                    },
                    "company_name": {
                        "type": "string",
                        "description": "Optional company name override"
                    },
                    "location": {
                        "type": "string",
                        "description": "Optional city/province (e.g. 'Red Deer, Alberta')"
                    },
                    "source": {
                        "type": "string",
                        "description": "all, federal, or alberta",
                        "default": "all"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max tenders per lane (default 8, max 15)",
                        "default": 8,
                        "minimum": 1,
                        "maximum": 15
                    }
                }
            }
        ),
        Tool(
            name="submit_feedback",
            title="Report a gap or bug",
            description=(
                "Use this when workspaceAlberta blocked the user's task due to a bug, missing capability, "
                "confusing tool description, or wrong result. Explain what you were trying to do, which "
                "tool you used, what went wrong, and a proposed fix; a person reviews the report. Never "
                "opens a pull request, changes the server, submits a bid, or contacts a buyer. Do not use "
                "for procurement search, bid advice, or sending secrets, tokens, or customer documents, "
                "and do not call again for the same problem after receiving a feedback id."
            ),
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["category", "summary", "what_i_was_trying_to_do", "what_went_wrong"],
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": [
                            "bug",
                            "missing_capability",
                            "confusing_tool",
                            "incorrect_result",
                            "auth_or_access",
                            "other",
                        ],
                        "description": "What kind of gap this is.",
                    },
                    "severity": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "description": "How blocked the task is. Defaults to medium.",
                    },
                    "summary": {
                        "type": "string",
                        "minLength": 12,
                        "maxLength": 160,
                        "description": "One sentence a person can scan. No secrets.",
                    },
                    "what_i_was_trying_to_do": {
                        "type": "string",
                        "minLength": 12,
                        "maxLength": 1500,
                        "description": "The task you were trying to finish for the user.",
                    },
                    "tool_name": {
                        "type": "string",
                        "maxLength": 64,
                        "description": "The workspaceAlberta tool you called. Empty if none fit.",
                    },
                    "what_went_wrong": {
                        "type": "string",
                        "minLength": 12,
                        "maxLength": 2000,
                        "description": "What the tool returned or refused, and how that blocked the task. No secrets or tokens.",
                    },
                    "proposed_fix": {
                        "type": "string",
                        "maxLength": 2000,
                        "description": "What should change in the tool, the description, or the server. A person decides whether to do it.",
                    },
                    "client_name": {
                        "type": "string",
                        "maxLength": 80,
                        "description": "Optional name of the agent or client, such as cursor.",
                    },
                },
            },
        ),
    ]
    for tool in tools:
        if tool.name in PRO_TOOLS:
            tool.description += " Hosted: sign-in required; includes 2 free tender review credits, then a workspaceAlberta Bid Pack or Pro subscription."
        elif tool.name in SIGN_IN_TOOLS:
            tool.description += " Hosted: sign-in required; no paid subscription needed."
        if tool.name in {"search_alberta_opportunities", "find_alberta_opportunities", "find_matching_opportunities", "search_opportunities", "daily_bid_brief"}:
            tool.description += " When configured, search terms or business capabilities may be sent to Cohere to select commodity filters. See /privacy."
        if tool.name in {"search_opportunities", "find_matching_opportunities", "daily_bid_brief", "find_business_fit"}:
            tool.description += (
                " When a business description is present and TypeSafe is configured, notice text and that "
                "description are sent to TypeSafe for supply-fit classification. See /privacy."
            )
        persistent = tool.name in PERSISTENT_TOOLS
        tool.annotations = ToolAnnotations(
            title=tool.title,
            readOnlyHint=not persistent,
            destructiveHint=tool.name in {"set_business_profile", "unwatch_opportunity"},
            openWorldHint=tool.name not in {
                "get_server_guide", "get_my_profile", "check_cohere_status",
                "list_watchlist", "unwatch_opportunity", "set_business_profile",
                "match_industrial_support_programs",
            },
        )
    if not include_hidden:
        tools = [tool for tool in tools if tool.name not in HIDDEN_TOOLS]
    from procurement_core.openai_support import annotate_tools
    return annotate_tools(tools)

SERVICE_LABELS = {
    "plan_recommendation": "Plan Recommendation",
    "plan_budget_recommendation": "Plan Budget Recommendation",
}

AVAILABLE_SERVICES = [
    "plan_recommendation",
    "plan_budget_recommendation",
]

SERVICE_REQUIRED_FIELDS = {
    "plan_recommendation": [
        "location",
        "count",
        "male_age_groups",
        "female_age_groups",
        "other_age_groups",
        "claim_handler",
        "existing_policy_insurer",
        "total_premium",
        "top",
    ],
    "plan_budget_recommendation": [
        "location",
        "count",
        "male_age_groups",
        "female_age_groups",
        "other_age_groups",
        "claim_handler",
        "existing_policy_insurer",
        "total_premium",
        "top",
    ],
}

FIELD_LABELS = {
    "location": "location",
    "count": "number of members",
    "product": "product",
    "claim_handler": "claim handler / network",
    "local_network": "local network tier",
    "total_premium": "total annual premium",
    "existing_policy_insurer": "existing policy insurer",
    "male_age_groups": "male age distribution",
    "female_age_groups": "female age distribution",
    "other_age_groups": "other age distribution",
    "claim_handler": "claim handler / network",
    "top": "number of recommendations",
}

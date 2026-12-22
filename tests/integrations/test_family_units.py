from app.integrations.family_units import (
    ai_member_count,
    count_family_units,
    family_unit_summary,
    normalize_individual_relations,
    target_group_for_counts,
    validate_individual_family,
)


def _m(relation: str, name: str = "X") -> dict:
    return {"full_name": name, "relation": relation}


def test_single_family_principal_spouse_children():
    members = [
        _m("principal", "A"),
        _m("wife", "B"),
        _m("kid", "C"),
        _m("children", "D"),
    ]
    assert count_family_units(members) == 1
    assert family_unit_summary(members)["total_members_for_recommendation"] == 1
    v = validate_individual_family(members)
    assert v["ok"] is True
    assert v["family_count"] == 1
    assert v["target_group"] == "individual"


def test_second_principal_still_individual_maxwell():
    """.NET: principalCount < 3 → Individual / MaxWell (allows 2 principals)."""
    members = [
        _m("principal", "A"),
        _m("wife", "B"),
        _m("child", "C"),
        _m("child", "D"),
        _m("principal", "E"),
    ]
    assert count_family_units(members) == 2
    v = validate_individual_family(members)
    assert v["ok"] is True
    assert v["family_count"] == 2
    assert v["target_group"] == "individual"
    assert v["total_members_for_recommendation"] == 2


def test_second_wife_does_not_create_new_principal():
    """Second spouse row stays Spouse (2) in .NET — still one principal."""
    members = [
        _m("principal", "A"),
        _m("spouse", "B"),
        _m("son", "C"),
        _m("daughter", "D"),
        _m("wife", "E"),
    ]
    assert count_family_units(members) == 1
    assert validate_individual_family(members)["ok"] is True


def test_spouse_without_principal_counts_as_head():
    members = [
        _m("principal", "A"),
        _m("Spouse w/o Principal", "B"),
    ]
    assert count_family_units(members) == 2
    assert validate_individual_family(members)["ok"] is True


def test_three_employees_not_individual():
    members = [_m("employee"), _m("employee"), _m("employee")]
    assert count_family_units(members) == 3
    v = validate_individual_family(members)
    assert v["ok"] is False
    assert v["target_group"] == "micro_group"


def test_two_employees_are_individual():
    assert count_family_units([_m("employee"), _m("employee")]) == 2
    assert validate_individual_family([_m("employee"), _m("employee")])["ok"] is True


def test_empty():
    assert count_family_units([]) == 0
    assert validate_individual_family([])["ok"] is False


def test_normalize_blank_first_as_principal():
    members = [
        {"full_name": "A", "relation": ""},
        _m("spouse", "B"),
        _m("child", "C"),
    ]
    notes = normalize_individual_relations(members)
    assert notes
    assert members[0]["relation"] == "principal"
    assert validate_individual_family(members)["ok"] is True


def test_ai_member_count_matches_frontend():
    assert ai_member_count(1, 4) == 1
    assert ai_member_count(2, 8) == 2
    assert ai_member_count(3, 8) == 8
    assert ai_member_count(5, 20) == 20


def test_target_group_bands():
    assert target_group_for_counts(1, 5) == "individual"
    assert target_group_for_counts(2, 9) == "individual"
    assert target_group_for_counts(3, 8) == "micro_group"
    assert target_group_for_counts(3, 10) == "large_group"

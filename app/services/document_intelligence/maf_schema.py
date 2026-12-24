"""
Medical Application Form (MAF) template — MaxHealth Individual 2026.

Drives extraction, portal MAF review, and the public client form.
Aligned to: "2026 MaxHealth Medical Application Form (Individual)".
"""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

MAF_TEMPLATE_VERSION = "maxhealth-individual-2026-v2"

# path -> definition. "condition" names a section rule in maf_extractor.section_visibility.
MAF_FIELDS: List[Dict[str, Any]] = [
    # Section A — Applicant’s details
    {"path": "personal.first_name", "label": "First name", "type": "string", "required": True},
    {"path": "personal.middle_name", "label": "Middle name", "type": "string", "required": False},
    {"path": "personal.family_name", "label": "Family name", "type": "string", "required": True},
    {"path": "personal.full_name", "label": "Full name (as per passport)", "type": "string", "required": False},
    {"path": "personal.relation", "label": "Relationship to applicant", "type": "string", "required": False},
    {"path": "personal.dob", "label": "Date of birth", "type": "date", "required": True},
    {"path": "personal.nationality", "label": "Nationality / country", "type": "string", "required": True},
    {"path": "personal.gender", "label": "Gender", "type": "enum", "options": ["Male", "Female"], "required": True},
    {"path": "personal.marital_status", "label": "Marital status", "type": "enum", "options": ["Single", "Married"], "required": False},
    {"path": "physical.height_cm", "label": "Height (cm)", "type": "number", "required": True},
    {"path": "physical.weight_kg", "label": "Weight (kg)", "type": "number", "required": True},
    # Chosen plan and payment
    {
        "path": "plan.chosen_plan",
        "label": "Chosen plan",
        "type": "enum",
        "options": ["MaxWell Elite", "MaxWell Prestige", "MaxWell Advanced"],
        "required": False,
    },
    {
        "path": "plan.payment_method",
        "label": "Payment method",
        "type": "enum",
        "options": ["Cheque Payment", "Bank Transfer", "Credit Card (Payment Link)"],
        "required": False,
    },
    {"path": "plan.requested_start_date", "label": "Requested start date", "type": "date", "required": False},
    # Section C — Additional health information (required when any Section B = Yes)
    {"path": "section_c.person_affected", "label": "Name of the person affected", "type": "string", "required": True, "condition": "section_c"},
    {"path": "section_c.question_number", "label": "Section B question number(s)", "type": "string", "required": True, "condition": "section_c"},
    {"path": "section_c.illness_or_problem", "label": "Illness / medical problem (and area of body if applicable)", "type": "string", "required": True, "condition": "section_c"},
    {"path": "section_c.symptoms_timeline", "label": "When symptoms occurred / last had symptoms", "type": "string", "required": True, "condition": "section_c"},
    {"path": "section_c.tests_investigations", "label": "Tests or investigations (dates, readings, results, diagnosis)", "type": "string", "required": False, "condition": "section_c"},
    {"path": "section_c.medication_treatment", "label": "Medication or treatment (name, dosage, frequency, dates)", "type": "string", "required": False, "condition": "section_c"},
    {"path": "section_c.current_status", "label": "Current status of illness (ongoing / recovered / recurrent)", "type": "string", "required": True, "condition": "section_c"},
    # Section D — Pregnancy declarations (application-level on the PDF; always shown)
    {"path": "maternity.currently_pregnant", "label": "(A) Is any person on this application currently pregnant?", "type": "boolean", "required": True},
    {"path": "maternity.pregnant_person_name", "label": "Name of the pregnant person", "type": "string", "required": False},
    {"path": "maternity.expected_delivery_date", "label": "Due date", "type": "date", "required": False},
    {"path": "maternity.previous_complications", "label": "Have there been any complications to date?", "type": "boolean", "required": False},
    {"path": "maternity.trying_to_get_pregnant", "label": "(B) Is any person on the application trying to get pregnant?", "type": "boolean", "required": True},
    {"path": "maternity.trying_person_name", "label": "Name of person trying to get pregnant", "type": "string", "required": False},
    {"path": "maternity.last_menstrual_period", "label": "(C) Date of the last menstrual period", "type": "date", "required": False},
    {"path": "maternity.fertility_treatment", "label": "(D) Is any person undergoing any form of fertility treatment?", "type": "boolean", "required": True},
    {"path": "maternity.fertility_person_name", "label": "Name of person undergoing fertility treatment", "type": "string", "required": False},
    # Section E
    {"path": "comments.supporting_information", "label": "Supporting information / comments", "type": "string", "required": False},
    # Section F — Disclaimer & signature
    {
        "path": "signature.acknowledgement",
        "label": "I have read and agree to the Section F declaration",
        "type": "boolean",
        "required": True,
    },
    {"path": "signature.applicant_name", "label": "Signature of applicant (full name)", "type": "string", "required": True},
    {"path": "signature.date", "label": "Date signed", "type": "date", "required": False},
]

# Section B — Confidential Health Questionnaire (Q1–Q17)
DECLARATIONS: List[Dict[str, str]] = [
    {"code": "B01", "question": "1. Neoplasms/Cancer (benign or malignant) including breast lumps, polyps, cysts or moles?"},
    {"code": "B02", "question": "2. Diseases of the endocrine/digestive system, nutritional, metabolic and immunity diseases (diabetes, IBS, Crohn’s, goitre, thyroid, ulcerative colitis)?"},
    {"code": "B03", "question": "3. Diseases of blood and blood-forming organs, anaemia, hepatitis, liver disorders (cirrhosis, hepatic failure, transplant, fatty liver)?"},
    {"code": "B04", "question": "4. Mental / psychiatric conditions (anxiety, depression, bipolar, stress, eating disorders or substance abuse)?"},
    {"code": "B05", "question": "5. Diseases of the nervous system and sense organs (ears, nose, eyes) e.g. cataracts, retina, infections, hearing loss, sinusitis, tonsillitis?"},
    {"code": "B06", "question": "6. Any heart or circulatory disorders (chest pain, heart attack, high blood pressure, cholesterol, angina, arrhythmia, clot, thrombosis, etc.)?"},
    {"code": "B07", "question": "7. Diseases of the respiratory system (asthma, pulmonary disease, bronchitis)?"},
    {"code": "B08", "question": "8. Diseases of genitourinary system, kidney diseases and breast disorders?"},
    {"code": "B09", "question": "9. Pregnancy, complications of pregnancy, childbirth and the puerperium incl. abortions?"},
    {"code": "B10", "question": "10. Diseases of the skin and subcutaneous tissue (psoriasis, eczema, etc.)?"},
    {"code": "B11", "question": "11. Any musculoskeletal condition (arthritis, joint/back pain, gout, fracture, sprain, ankylosing spondylitis, etc.)?"},
    {"code": "B12", "question": "12. Congenital anomalies / hereditary or genetic diseases (cleft palate, spina bifida, hernia, thalassemia, Down’s, cystic fibrosis, etc.)?"},
    {"code": "B13", "question": "13. Gynaecological, reproductive, urinary or genital conditions (fibroids, menstrual, prostate, testicular problems, etc.)?"},
    {"code": "B14", "question": "14. Injuries, poisoning, and diseases caused by infections or parasites (TB, herpes, worms, cholera, typhoid, etc.)?"},
    {"code": "B15", "question": "15. Previously admitted to hospital or had any surgical procedures?"},
    {"code": "B16", "question": "16. Brain or neurological disorders (stroke, epilepsy, migraines, Parkinson’s, Alzheimer’s, MS, SLE, etc.)?"},
    {"code": "B17", "question": "17. Any other condition, symptom, planned investigation, follow-up, surgery or treatment not already mentioned?"},
]


class FieldValue(BaseModel):
    value: Any = None
    confidence: float = 0.0
    needs_review: bool = False


class DeclarationAnswer(BaseModel):
    code: str
    question: str
    answer: Optional[bool] = None  # True = "Yes"
    details: Optional[str] = None
    confidence: float = 0.0
    needs_review: bool = False


class MafMemberPrefill(BaseModel):
    fields: Dict[str, FieldValue] = Field(default_factory=dict)
    declarations: List[DeclarationAnswer] = Field(default_factory=list)
    bmi: Optional[float] = None
    sections: Dict[str, bool] = Field(default_factory=dict)
    missing_required: List[str] = Field(default_factory=list)


class MafPrefill(BaseModel):
    template_version: str = MAF_TEMPLATE_VERSION
    members: List[MafMemberPrefill] = Field(default_factory=list)
    low_confidence_fields: List[str] = Field(default_factory=list)
    overall_confidence: float = 0.0
    any_declaration_yes: bool = False


def field_definitions() -> Dict[str, Any]:
    """Template description for the portal's MAF screen."""
    return {
        "template_version": MAF_TEMPLATE_VERSION,
        "fields": MAF_FIELDS,
        "declarations": DECLARATIONS,
        "form_title": "MaxHealth Medical Application Form (Individual) 2026",
        "sections": [
            {"id": "personal", "title": "Section A — Applicant’s details"},
            {"id": "physical", "title": "Section A — Height & weight"},
            {"id": "plan", "title": "Chosen plan and payment"},
            {"id": "declarations", "title": "Section B — Confidential health questionnaire"},
            {"id": "section_c", "title": "Section C — Additional health information"},
            {"id": "maternity", "title": "Section D — Pregnancy declarations"},
            {"id": "comments", "title": "Section E — Supporting information"},
            {"id": "signature", "title": "Section F — Declaration & signature"},
        ],
    }

_client = None
_client_error = None


def _get_client():
    global _client, _client_error
    if _client or _client_error:
        return _client
    try:
        from app.config import settings
        if not settings.CHAT_USE_OPENAI or not settings.OPENAI_API_KEY:
            _client_error = RuntimeError("CHAT_USE_OPENAI disabled or OPENAI_API_KEY missing")
            _client = None
            return None
        from openai import AsyncOpenAI
        _client = AsyncOpenAI()
    except Exception as exc:
        _client_error = exc
        _client = None
    return _client


import random

def _static_question(field: str) -> str:
    label = (field or "").strip().lower()
    questions_mapping = {
        "location": [
            "Which location or emirate are you based in?",
            "Can you tell me your current location?",
            "Where are you residing currently?",
            "Please provide your city or emirate.",
            "What is your current location for the insurance plan?"
        ],
        "number of members": [
            "How many members need to be covered?",
            "What is the total number of members to be insured?",
            "Please specify the number of individuals to be covered.",
            "How many people are you looking to insure?",
            "Can you provide the count of members for the insurance?"
        ],
        "product": [
            "Which product are you interested in (MaxMed, MaxFlex, MaxGlobal, MaxWell)?",
            "Please select the product you are interested in.",
            "What insurance product are you looking for?",
            "Which insurance plan do you prefer?",
            "Can you specify the product you want?"
        ],
        "claim handler / network": [
            "Which claim handler/network do you prefer (MEDNET, NAS, NEURON)?",
            "Please choose your preferred claim handler.",
            "Who is your preferred network provider?",
            "Can you specify the network you want to use?",
            "Which network are you currently using?"
        ],
        "local network tier": [
            "Do you have a preferred local network tier (e.g., Gold, CN, GN)?",
            "What local network tier do you prefer?",
            "Please specify your local network tier.",
            "Which tier are you looking for in your network?",
            "Can you provide your preferred network tier?"
        ],
        "total annual premium": [
            "What is the total annual premium you are paying (if any)?",
            "Please specify your annual premium amount.",
            "How much is your total premium for the year?",
            "What is your yearly premium cost?",
            "Can you provide the total premium amount?"
        ],
        "existing policy insurer": [
            "Who is your existing policy insurer (if any)?",
            "Please specify your current insurer.",
            "Who is your current policy provider?",
            "Which insurer are you currently with?",
            "Can you tell me your existing insurer?"
        ],
        "male age distribution": [
            "Please share the male age distribution (e.g., 0-18=2, 19-34=3, 35-50=1).",
            "What is the age distribution for males?",
            "Can you provide the male age groups and counts?",
            "Please list the male age distribution.",
            "How are the males distributed by age?"
        ],
        "female age distribution": [
            "Please share the female age distribution (e.g., 0-18=1, 19-34=2).",
            "What is the age distribution for females?",
            "Can you provide the female age groups and counts?",
            "Please list the female age distribution.",
            "How are the females distributed by age?"
        ],
        "other age distribution": [
            "Please share any other age distribution (or reply 'none').",
            "What is the age distribution for others?",
            "Can you provide the other age groups and counts?",
            "Please list the other age distribution.",
            "How are the other individuals distributed by age?"
        ],
        "number of recommendations": [
            "How many recommendations do you want to see? (default is 10)",
            "Please specify the number of recommendations you need.",
            "How many plan options would you like to receive?",
            "What is the number of recommendations you want?",
            "Can you tell me how many suggestions you need?"
        ],
    }
    questions = questions_mapping.get(label, [f"Please provide {field}."])
    return random.choice(questions)


async def generate_question(field: str):

    client = _get_client()
    if not client:
        return _static_question(field)

    prompt = f"""
You are insurance assistant.

Ask natural conversational question for:

FIELD: {field}
"""

    res = await client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
    )

    return res.choices[0].message.content.strip()

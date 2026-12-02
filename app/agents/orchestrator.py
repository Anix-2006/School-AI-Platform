"""LangGraph orchestrator: classifies intent, routes to one specialist
agent node, then ends the turn. Checkpointed per-conversation so the
communication agent keeps context across turns without every agent
needing to re-fetch history.

Intent comes from the trained embedding classifier when it is confident,
otherwise from the LLM router. The insight agent is not routed here - it
runs as a batch job (app/tasks/daily_batch.py)."""

import logging
import re
import time

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage, SystemMessage

from app.config import settings
from app.agents.state import AgentState
from app.agents.daily_update_agent import daily_update_node
from app.agents.academic_agent import academic_node
from app.agents.communication_agent import communication_node
from app.agents.parent_teacher_agent import parent_teacher_node
from app.agents.intent_classifier import IntentClassifier

logger = logging.getLogger(__name__)

router_llm = ChatOpenAI(model=settings.openai_model_fast, api_key=settings.openai_api_key)
intent_classifier = IntentClassifier.load()

# Route definitions double as the labeling guide for data/intent/*.jsonl.
ROUTER_PROMPT = """Classify the parent's latest message into exactly one route.
Parents write in English, Hindi, or Hinglish (romanized Hindi).

- "daily_update" - a specific day at school: attendance, being late or
  leaving early, homework, diary notes, care log (nap, meals, mood),
  today's class activity.
  e.g. "Was my child present today?", "Aaj ka homework kya hai?"
- "academic" - results and progress: marks, test/FA/SA scores, rank card,
  report card, syllabus chapter completion, developmental milestones,
  whether performance is improving or dropping.
  e.g. "How did she do in FA1 Maths?", "Mere bete ka rank kya hai?",
  "हिंदी का सिलेबस कितना पूरा हुआ?", "Which chapters are done in Maths?"
- "parent_teacher" - reaching or asking about a teacher: message or inform
  a teacher (late, leave, absence notice), meeting or call requests, who
  teaches a subject, teacher contact details, special requests for the
  teacher, complaints about a teacher, behaviour/bullying/wellbeing/
  safety concerns, AND what topics or projects the teacher entered for
  the class this term (including FA1/FA2/SA1/SA2 topic lists).
  e.g. "Please tell the class teacher she'll be late", "Who teaches Maths?",
  "What topics is the class covering in Mathematics this term?",
  "What FA1 Maths topics were covered?", "Which History topics has the
  teacher entered?", "Some kids keep pushing my son"
- "communication" - anything else: school timings, holidays, events, fees,
  transport, uniform, books, exam timetable, general curriculum overview,
  app settings, greetings and thanks.
  e.g. "When is the annual day?", "Fees kaise bharni hai?", "Thank you!"

Do not send "topics covered / topics entered / class covering this term"
to academic or daily_update when the parent is asking for the teacher's
topic list (use parent_teacher). Marks and rank stay academic.

Reply with only the route name, nothing else."""

ROUTE_TO_NODE = {
    "daily_update": "daily_update",
    "academic": "academic",
    "parent_teacher": "parent_teacher",
    "communication": "communication",
}


def _latest_user_text(messages: list) -> str:
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage) and isinstance(msg.content, str):
            return msg.content.strip()
    return ""


def _llm_route(state: AgentState) -> str:
    messages = [SystemMessage(content=ROUTER_PROMPT)] + state["messages"]
    response = router_llm.invoke(messages)
    route = response.content.strip().strip("\"'").lower()
    if route not in ROUTE_TO_NODE:
        route = "communication"  # safe default - most flexible agent
    return route


def router_node(state: AgentState) -> dict:
    started = time.perf_counter()
    text = _latest_user_text(state["messages"])
    # Teacher-entered term topics must beat the classifier, which often
    # maps "FA1 … topics" to academic because of the FA/SA label.
    topic_route = _term_topics_route(text)
    if topic_route:
        return {
            "route_to": topic_route,
            "intent": topic_route,
            "intent_source": "keyword",
            "intent_confidence": 1.0,
            "router_ms": round((time.perf_counter() - started) * 1000),
        }
    if state.get("channel") == "voice":
        keyword_route = _voice_keyword_route(text)
        if keyword_route:
            return {
                "route_to": keyword_route,
                "intent": keyword_route,
                "intent_source": "keyword",
                "intent_confidence": 1.0,
                "router_ms": round((time.perf_counter() - started) * 1000),
            }
    if intent_classifier is not None and text:
        try:
            prediction = intent_classifier.predict(text)
        except Exception:  # noqa: BLE001 - any classifier failure falls back to the LLM
            logger.warning("intent classifier failed; using LLM router", exc_info=True)
        else:
            if (
                prediction.intent in ROUTE_TO_NODE
                and prediction.confidence >= settings.intent_confidence_threshold
            ):
                return {
                    "route_to": prediction.intent,
                    "intent": prediction.intent,
                    "intent_source": "classifier",
                    "intent_confidence": prediction.confidence,
                    "router_ms": round((time.perf_counter() - started) * 1000),
                }

    route = _llm_route(state)
    return {
        "route_to": route,
        "intent": route,
        "intent_source": "llm",
        "intent_confidence": None,
        "router_ms": round((time.perf_counter() - started) * 1000),
    }


_VOICE_ROUTES = (
    ("daily_update", re.compile(
        r"\b(attendance|present|absent|late|homework|diary|आज|उपस्थिति|हाज़िर|गृहकार्य|होमवर्क)\b",
        re.IGNORECASE,
    )),
    ("academic", re.compile(
        r"\b(mark|marks|score|rank|rank card|syllabus|chapter|fa\s*\d|sa\s*\d|"
        r"अंक|रैंक|पाठ्यक्रम|सिलेबस|अध्याय)\b",
        re.IGNORECASE,
    )),
)

_TOPIC_LIST = re.compile(
    r"\b(topics?|projects?|assignments?|covering|being taught|teacher entered|"
    r"class covering|topic list)\b",
    re.IGNORECASE,
)
_SCORE_WORDS = re.compile(
    r"\b(mark|marks|score|scores|rank|result|results|report card|how did|"
    r"number|numbers|अंक|रैंक|मार्क्स)\b",
    re.IGNORECASE,
)
_SYLLABUS_PROGRESS = re.compile(
    r"\b(syllabus|chapters?\s+(done|completed|finished)|how much .+ covered|"
    r"सिलेबस|पाठ्यक्रम)\b",
    re.IGNORECASE,
)


def _term_topics_route(text: str) -> str | None:
    """Route teacher-entered term topic lists to parent_teacher."""
    if not text or not _TOPIC_LIST.search(text):
        return None
    if _SCORE_WORDS.search(text) or _SYLLABUS_PROGRESS.search(text):
        return None
    return "parent_teacher"


def _voice_keyword_route(text: str) -> str | None:
    """Skip the router model only for unambiguous English/Hindi school intents."""
    for route, pattern in _VOICE_ROUTES:
        if pattern.search(text):
            return route
    return None


def _timed_agent(node):
    def run(state: AgentState) -> dict:
        started = time.perf_counter()
        result = node(state)
        return {
            **result,
            "agent_llm_ms": round((time.perf_counter() - started) * 1000),
        }

    return run


def route_decision(state: AgentState) -> str:
    return state["route_to"]


def build_graph():
    graph = StateGraph(AgentState)

    graph.add_node("router", router_node)
    graph.add_node("daily_update", _timed_agent(daily_update_node))
    graph.add_node("academic", _timed_agent(academic_node))
    graph.add_node("communication", _timed_agent(communication_node))
    graph.add_node("parent_teacher", _timed_agent(parent_teacher_node))

    graph.set_entry_point("router")
    graph.add_conditional_edges("router", route_decision, ROUTE_TO_NODE)
    graph.add_edge("daily_update", END)
    graph.add_edge("academic", END)
    graph.add_edge("communication", END)
    graph.add_edge("parent_teacher", END)

    # MemorySaver for dev - swap for a Postgres checkpointer in production
    # so conversation state survives restarts and scales across replicas.
    checkpointer = MemorySaver()
    return graph.compile(checkpointer=checkpointer)


orchestrator_graph = build_graph()

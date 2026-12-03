from app.dependencies import llm
from app.tools.calculator import calculate
from app.tools.chat_history import chat_stats, search_chat_history, summarize_chat_history
from app.tools.currency import convert_currency
from app.tools.datetime_tool import date_calculate
from app.tools.bot_profile import show_bot_picture
from app.tools.image_gen import generate_image
from app.tools.image_analyze import analyze_image
from app.tools.naver_extra import naver_encyclopedia, naver_local_search
from app.tools.schedule import (
    cancel_recurring_reminder,
    list_recurring_reminders,
    schedule_recurring_reminder,
)
from app.tools.units import convert_unit
from app.tools.wikipedia import wikipedia_lookup
from app.tools.finance_research import compare_stocks, get_stock_news, get_stock_snapshot, summarize_korean_stock_market
from app.tools.condition_alert import (
    cancel_condition_alert,
    create_price_alert,
    create_rain_alert,
    list_condition_alerts,
)
from app.tools.deep_research import start_deep_research
from app.tools.dutch_pay import split_bill
from app.tools.maplestory import (
    get_maple_events,
    lookup_maplestory_character,
    maple_growth,
    maple_guild_ranking,
    maple_spec_whatif,
    maple_stat_equivalents,
)
from app.tools.memory import forget_user_memory, get_user_memory, remember_user_fact
from app.tools.meso import get_maple_meso_price
from app.tools.maple_sim_tools import cube_simulate, starforce_simulate
from app.tools.pick_tools import lotto_numbers, lotto_odds, pick_one, recommend_menu
from app.tools.reminder import cancel_reminder, create_reminder, list_reminders
from app.tools.research import compare_sources, research_web
from app.tools.search import naver_search, web_search
from app.tools.stock import get_stock_quote
from app.tools.url_reader import read_url, summarize_url
from app.tools.weather import get_weather

tools = [
    lookup_maplestory_character,
    get_maple_meso_price,
    get_stock_quote,
    naver_search,
    web_search,
    get_weather,
    summarize_chat_history,
    search_chat_history,
    read_url,
    summarize_url,
    research_web,
    compare_sources,
    get_user_memory,
    remember_user_fact,
    forget_user_memory,
    create_reminder,
    list_reminders,
    cancel_reminder,
    get_stock_news,
    get_stock_snapshot,
    compare_stocks,
    summarize_korean_stock_market,
    generate_image,
    show_bot_picture,
    starforce_simulate,
    cube_simulate,
    recommend_menu,
    pick_one,
    lotto_numbers,
    lotto_odds,
    chat_stats,
    analyze_image,
    calculate,
    wikipedia_lookup,
    convert_currency,
    naver_encyclopedia,
    naver_local_search,
    date_calculate,
    convert_unit,
    schedule_recurring_reminder,
    list_recurring_reminders,
    cancel_recurring_reminder,
    maple_spec_whatif,
    maple_stat_equivalents,
    maple_growth,
    maple_guild_ranking,
    get_maple_events,
    create_price_alert,
    create_rain_alert,
    list_condition_alerts,
    cancel_condition_alert,
    split_bill,
    start_deep_research,
]
llm_with_tools = llm.bind_tools(tools)

__all__ = [
    "get_maple_meso_price",
    "get_stock_quote",
    "get_weather",
    "lookup_maplestory_character",
    "naver_search",
    "web_search",
    "summarize_chat_history",
    "search_chat_history",
    "read_url",
    "summarize_url",
    "research_web",
    "compare_sources",
    "get_user_memory",
    "remember_user_fact",
    "forget_user_memory",
    "create_reminder",
    "list_reminders",
    "cancel_reminder",
    "get_stock_news",
    "get_stock_snapshot",
    "compare_stocks",
    "summarize_korean_stock_market",
    "generate_image",
    "show_bot_picture",
    "starforce_simulate",
    "cube_simulate",
    "recommend_menu",
    "pick_one",
    "lotto_numbers",
    "lotto_odds",
    "chat_stats",
    "analyze_image",
    "calculate",
    "wikipedia_lookup",
    "convert_currency",
    "naver_encyclopedia",
    "naver_local_search",
    "date_calculate",
    "convert_unit",
    "schedule_recurring_reminder",
    "list_recurring_reminders",
    "cancel_recurring_reminder",
    "maple_spec_whatif",
    "maple_stat_equivalents",
    "maple_growth",
    "maple_guild_ranking",
    "get_maple_events",
    "create_price_alert",
    "create_rain_alert",
    "list_condition_alerts",
    "cancel_condition_alert",
    "split_bill",
    "start_deep_research",
    "tools",
    "llm_with_tools",
]

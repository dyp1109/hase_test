import sqlite3

import streamlit as st

from branch_finder.conversation import ConversationState, submit
from branch_finder.database import catalog
from branch_finder.retrieval import SERVICE_PREDICATES

st.set_page_config(page_title="Branch Finder Chat", layout="wide")
st.title("Branch Finder Chat")
st.caption("Find published facilities, refine your search, and ask about a branch. English supported.")
if "conversation" not in st.session_state:
    st.session_state.conversation = ConversationState()
state = st.session_state.conversation

LABELS = {
    "site_name_en": "Location", "site_address_en": "Address", "sub_district_name": "District",
    "counter_service": "Counter service", "cash_deposit_machine": "Cash deposit machine",
    "cash_deposit_currency": "Deposit currencies", "cash_withdrawal_currency": "Withdrawal currencies",
    "branch_hours_weekdays": "Branch hours (weekdays)", "branch_hours_saturday": "Branch hours (Saturday)",
    "branch_hours_sunday": "Branch hours (Sunday)", "self_service_hours_en": "Self-service hours",
    "service_hour_remark_en": "Hours qualifications", "notification_en": "Notifications",
    "remark_en": "Remarks", "citation": "Evidence", "personal_accounts_opening": "Account opening",
    "cheque_deposit_status_or_cutoff": "Cheque deposit service/cut-off", "atm_type_code": "ATM type",
    "atm_type_name": "ATM type", "passbook_update_machine": "Passbook update machine",
    "wealth_management": "Wealth management", "securities_service": "Securities",
    "safe_deposit_box_service": "Safe deposit box service",
}
FLAG_FIELDS = {"counter_service", "cash_deposit_machine", "personal_accounts_opening",
               "passbook_update_machine", "wealth_management", "securities_service", "safe_deposit_box_service"}


def display_value(name, value):
    if value is None or value == "":
        return "Unspecified"
    if name in FLAG_FIELDS:
        return {"Y": "Available", "N": "Not available"}.get(value, value)
    if name == "atm_type_code":
        return {"Y": "ATM", "Y*": "ATM with RMB", "YFCM": "ATM with foreign currency", "N": "Not available"}.get(value, value)
    if name == "cheque_deposit_status_or_cutoff" and value == "N":
        return "Not available"
    return value

with st.sidebar:
    if st.button("New chat"):
        st.session_state.conversation = ConversationState()
        st.rerun()
    st.subheader("Try a conversation")
    st.write("Find cash deposit machines in Central & Western.")
    st.write("Only staffed branches.")
    st.write("What about Wanchai?")
    st.write("What are the first one's hours?")
    st.caption("Document retrieval is not connected yet. Policy questions remain unanswered.")
    try:
        with st.expander("Supported districts"):
            st.write(", ".join(catalog()["districts"]))
    except sqlite3.Error:
        st.error("Database unavailable. Follow the README setup instructions.")


def render_message(message):
    with st.chat_message(message["role"]):
        if message.get("status") == "error":
            st.error(message["content"])
        else:
            st.write(message["content"])
        result = message.get("result")
        details = message.get("details")
        if result and result["rows"]:
            columns = ["site_name_en", "site_address_en", "sub_district_name", "counter_service",
                       "cash_deposit_machine", "cash_deposit_currency", "cash_withdrawal_currency",
                       "branch_hours_weekdays", "branch_hours_saturday", "branch_hours_sunday",
                       "self_service_hours_en", "service_hour_remark_en", "notification_en", "remark_en", "citation"]
            for service in result["intent"]["services"]:
                column = SERVICE_PREDICATES[service].split()[0]
                if column not in columns:
                    columns.insert(4, column)
            st.dataframe([{"No.": index, **{LABELS[k]: display_value(k, row[k]) for k in columns}}
                          for index, row in enumerate(result["rows"], 1)], hide_index=True)
        if details:
            st.table([{"Detail": LABELS[name], "Published value": display_value(name, value)}
                      for name, value in message["facts"].items()])
            st.caption("Citation: " + details["citation"])
        metadata = (result or details or {}).get("metadata")
        if metadata:
            st.caption(f"Snapshot imported at {metadata['imported_at_utc']} (not source publication time).")
            st.caption("Published facilities are not live availability. Blank values mean unspecified. Read qualifications alongside hours.")
            st.markdown(f"[Branch data source]({metadata['source_url']})")
        if message["role"] == "assistant":
            with st.expander("Retrieval details and evidence"):
                st.json({key: value for key, value in message.items() if key not in {"id", "role", "content", "facts"}})
        if result and message["id"] == state.latest_result_message and result["page"] * 20 < result["total"]:
            if st.button("Show more", key="more_" + message["id"]):
                submit(state, more=True)
                st.rerun()


if not state.messages:
    with st.chat_message("assistant"):
        st.write("Hello! Which district, address, or branch would you like to search? You can ask for all locations too.")
for message in state.messages:
    render_message(message)

if state.retry_question:
    if st.button("Retry last request"):
        with st.spinner("Retrying…"):
            submit(state, retry=True)
        st.rerun()

if question := st.chat_input("Ask a question or follow up on a branch"):
    with st.spinner("Finding supported evidence…"):
        submit(state, question)
    st.rerun()

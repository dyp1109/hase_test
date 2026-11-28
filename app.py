import sqlite3

import streamlit as st

from branch_finder.attachments import source_attachments
from branch_finder.conversation import ConversationState, submit
from branch_finder.database import district_names
from branch_finder.documents import SQLiteDocumentRetriever
from branch_finder.retrieval import SERVICE_PREDICATES

st.set_page_config(page_title="Branch Finder Chat", layout="wide")
st.title("Branch Finder Chat")
st.caption("Find published facilities and banking guidance supported by reviewed documents. English supported.")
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
    "cheque_deposit_status_or_cutoff": "Cheque deposit service/cut-off",
    "atm_type_name": "ATM type", "passbook_update_machine": "Passbook update machine",
    "wealth_management": "Wealth management", "securities_service": "Securities",
    "safe_deposit_box_service": "Safe deposit box service",
    "distance_m": "Distance (m)", "match_reason": "Match reason",
}
FLAG_FIELDS = {"counter_service", "cash_deposit_machine", "personal_accounts_opening",
               "passbook_update_machine", "wealth_management", "securities_service", "safe_deposit_box_service"}


def display_value(name, value):
    if value is None or value == "":
        return "Unspecified"
    if name == "distance_m":
        return round(value)
    if name == "match_reason":
        return {"text": "Text match", "nearby": "Within 500 m", "both": "Text and nearby"}.get(value, value)
    if name in FLAG_FIELDS:
        return {"Y": "Available", "N": "Not available"}.get(value, value)
    if name == "cheque_deposit_status_or_cutoff" and value == "N":
        return "Not available"
    return value

with st.sidebar:
    if st.button("New chat"):
        st.session_state.conversation = ConversationState()
        st.rerun()
    st.subheader("Try a conversation")
    st.write("Find cash deposit machines in Central & Western.")
    st.write("Find branches near Sheung Shui.")
    st.write("Only staffed branches.")
    st.write("What about Wanchai?")
    st.write("What are the first one's hours?")
    st.write("What identification documents are required to open an account?")
    st.write("Find account-opening branches in Central and explain what to bring.")
    readiness = SQLiteDocumentRetriever().readiness()
    if not readiness["available"]:
        st.caption("Document evidence is unavailable. Build the document database to enable banking guidance.")
    elif not readiness["approved"]:
        st.caption("No reviewed document evidence is available yet. Relevant passages need review and approval before answers can use them.")
    else:
        st.caption(f"Reviewed document evidence: {readiness['approved']} passages available.")
    try:
        with st.expander("Supported districts"):
            st.write(", ".join(district_names()))
    except sqlite3.Error:
        st.error("Database unavailable. Follow the README setup instructions.")


def render_message(message):
    with st.chat_message(message["role"]):
        if message.get("status") == "error":
            st.error(message["content"])
        else:
            st.write(message["content"])
        result = message.get("result")
        if result:
            attachments = source_attachments(result)
            if attachments:
                st.markdown("**Source documents**")
                for index, attachment in enumerate(attachments):
                    labels = ", ".join(f"[{label}]" for label in attachment.labels)
                    pages = ", ".join(map(str, attachment.pages))
                    st.caption(f"{labels} {attachment.filename} — PDF pages {pages}")
                    if attachment.data is None:
                        st.caption("Source PDF unavailable")
                    else:
                        st.download_button(
                            label=f"Download {attachment.filename}", data=attachment.data,
                            file_name=attachment.filename, mime="application/pdf",
                            key=f"source_pdf_{message['id']}_{index}", on_click="ignore",
                        )
        if result and result["rows"]:
            columns = ["site_name_en", "site_address_en", "sub_district_name", "counter_service",
                       "cash_deposit_machine", "cash_deposit_currency", "cash_withdrawal_currency",
                       "branch_hours_weekdays", "branch_hours_saturday", "branch_hours_sunday",
                       "self_service_hours_en", "service_hour_remark_en", "notification_en", "remark_en", "citation"]
            if "match_reason" in result["rows"][0]:
                columns[3:3] = ["distance_m", "match_reason"]
            for service in result["intent"]["services"]:
                column = "atm_type_name" if service == "atm" else SERVICE_PREDICATES[service].split()[0]
                if column not in columns:
                    columns.insert(4, column)
            table = []
            for index, row in enumerate(result["rows"], 1):
                displayed = {"No.": index}
                for column in columns:
                    value = row[column]
                    if column == "atm_type_name" and not value:
                        value = row["atm_type_code"]
                    displayed[LABELS[column]] = display_value(column, value)
                table.append(displayed)
            st.dataframe(table, hide_index=True)
        if result and result.get("evidence_sources"):
            with st.expander("Answer sources"):
                for source in result["evidence_sources"]:
                    if source["kind"] == "document":
                        pages = ", ".join(map(str, source["source_pages"]))
                        st.write(f"[{source['label']}] {source['filename']} — {source['section']} — PDF pages {pages}")
                    else:
                        st.write(f"[{source['label']}] Published branch SQL evidence: {source.get('location', 'search summary')}")
        metadata = (result or {}).get("metadata")
        if metadata:
            st.caption(f"Snapshot imported at {metadata['imported_at_utc']} (not source publication time).")
            st.caption("Published facilities are not live availability. Blank values mean unspecified. Read qualifications alongside hours.")
            st.markdown(f"[Branch data source]({metadata['source_url']})")
        if message["role"] == "assistant":
            with st.expander("Retrieval details and evidence"):
                st.json({key: value for key, value in message.items() if key not in {"id", "role", "content", "facts"}})


if not state.messages:
    with st.chat_message("assistant"):
        st.write("Hello! Ask about a branch, banking procedures, or both. For branch searches, provide a location or ask for all locations.")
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

import streamlit as st
import requests

st.title("Chat with MaxAI Assistant")

# Initialize session state
if 'messages' not in st.session_state:
    st.session_state['messages'] = []

# Function to display chat messages
def display_messages():
    for message in st.session_state['messages']:
        if message['role'] == 'user':
            st.write(f"**You:** {message['content']}")
        else:
            st.write(f"**MaxAI:** {message['content']}")

# Function to send a message to the chat API
def send_message(user_message):
    response = requests.post(
        "http://localhost:8088/api/v1/chat",
        json={"user_id": "test_user", "message": user_message}
    )
    if response.status_code == 200:
        return response.json().get("message")
    else:
        return "Error: Could not reach the chat service."

# Input box for user message
user_input = st.text_input("You:", "")

# Send button
if st.button("Send"):
    if user_input:
        st.session_state['messages'].append({"role": "user", "content": user_input})
        bot_response = send_message(user_input)
        st.session_state['messages'].append({"role": "bot", "content": bot_response})

# Display chat messages
display_messages()

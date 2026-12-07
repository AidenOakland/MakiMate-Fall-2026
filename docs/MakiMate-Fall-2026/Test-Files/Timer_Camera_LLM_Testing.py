# Gemini says this should read the .txt file:
# llm_base64_payload.txt 
# As long as it is in the same folder as this script.
# Please disregard if you already have a file doing this. 
# I wasn't sure whether you have it reading the base64 string from a file already 
# or if you have it reading straight from the camera. 
# I obviously have no way of testing this,
# so I just put together this script since Gemini recommended it as my "next step" lol
# Do whatever needs doing or don't use it at all lol

import requests

# 1. Read the massive text string from the llm_base64_payload.txt file
with open("llm_base64_payload.txt", "r") as file:
    base64_string = file.read().strip()

# 2. Point to the LOCAL Ollama server (localhost)
# THIS IS SOME GENERIC LLM SERVER URL, YOU WILL HAVE TO UPDATE THIS TO YOUR LOCAL SERVER
llm_server_url = "http://localhost:11434/api/generate"

# 3. Build the JSON payload with the text string
payload = {
    "model": "qwen-vl", # you can change this if you're using llava or another model
    "prompt": "Read the time displayed on this timer. Output only the numbers.",
    "images": [base64_string],
    "stream": False
}

print("Sending data to local LLM...")

# 4. Fire it off and print what the AI says
try:
    response = requests.post(llm_server_url, json=payload)
    
    # Ollama returns a JSON dictionary, we just want the 'response' text
    answer = response.json().get("response", "No response text found in the payload.")
    
    print("\n--- LLM READOUT ---")
    print(answer)
    print("-------------------")
    
except Exception as e:
    print(f"Error reaching local server: {e}")

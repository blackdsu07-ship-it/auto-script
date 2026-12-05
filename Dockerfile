# Runs the whole app (UI + headless Chromium) on any server that can run Docker.
# The base image already contains Playwright + browsers + the Linux libraries they need.
FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
WORKDIR /app
RUN pip install --no-cache-dir streamlit pandas streamlit-image-coordinates
COPY . .
ENV RR_REMOTE=1
EXPOSE 8501
CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0"]

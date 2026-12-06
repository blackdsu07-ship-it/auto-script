# Runs the whole app (UI + headless Chromium) on any host that can run Docker.
# The base image already contains Playwright, the browsers and the Linux libraries they need.
FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
WORKDIR /app
RUN pip install --no-cache-dir streamlit pandas streamlit-image-coordinates
COPY . .
ENV RR_REMOTE=1
ENV PORT=8501
EXPOSE 8501
# Hosts such as Render / Railway / Fly set $PORT; locally it falls back to 8501.
CMD streamlit run app.py --server.port=${PORT} --server.address=0.0.0.0

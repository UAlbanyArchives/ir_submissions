FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends pandoc libreoffice-writer \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py config.py integrations.py approved_handoff.py mapper.py state_store.py accessibility_report_docx.py accessibility_report_summary.py ./
COPY templates/ ./templates/
CMD ["python", "-u", "main.py"]

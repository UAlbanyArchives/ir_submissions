FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py config.py filenames.py integrations.py logging_config.py workflow.py mapper.py state_store.py sandbox_client.py accessibility_report_docx.py accessibility_report_summary.py ./
COPY templates/ ./templates/
CMD ["python", "-u", "main.py"]

FROM python:3.12-slim
WORKDIR /app
COPY llm_budget_guard.py ./
# Ledger lives here when guard/report run in the container; mount a volume
# over /data to persist it:  docker run -v lbg-data:/data ...
ENV LLM_BUDGET_GUARD_DB=/data/spend.db
RUN mkdir -p /data
ENTRYPOINT ["python3", "llm_budget_guard.py"]
CMD ["--help"]

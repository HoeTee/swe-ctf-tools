ARG BASE_IMAGE
FROM ${BASE_IMAGE}
WORKDIR /opt/self-eval
RUN python -m pip install --no-cache-dir fastapi "uvicorn[standard]" python-multipart
COPY self_eval_app.py /opt/self-eval/self_eval_app.py
COPY self_eval_fastapi_app.py /opt/self-eval/self_eval_fastapi_app.py
COPY metadata.json /opt/self-eval/metadata.json
COPY test.patch /opt/self-eval/test.patch
COPY static /opt/self-eval/static
ENV PORT=8080 SELF_EVAL_META=/opt/self-eval/metadata.json
EXPOSE 8080
CMD ["python", "/opt/self-eval/self_eval_fastapi_app.py"]

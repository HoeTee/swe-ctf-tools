ARG BASE_IMAGE
FROM ${BASE_IMAGE}
WORKDIR /opt/self-eval
COPY self_eval_app.py /opt/self-eval/self_eval_app.py
COPY metadata.json /opt/self-eval/metadata.json
COPY test.patch /opt/self-eval/test.patch
COPY static /opt/self-eval/static
ENV PORT=8080 SELF_EVAL_META=/opt/self-eval/metadata.json
EXPOSE 8080
CMD ["python", "/opt/self-eval/self_eval_app.py"]

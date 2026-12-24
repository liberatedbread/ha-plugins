ARG BUILD_FROM
FROM ${BUILD_FROM}

RUN pip install --no-cache-dir 'aiohttp==3.13.3'

COPY cloud_standin /opt/cloud_standin/cloud_standin
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]

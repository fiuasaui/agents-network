# Образ песочницы ассистента Agents Network: Python и библиотеки заранее, сети в контейнере нет, OCR нет —
# картинки модель видит сама. Свою библиотеку — строкой сюда, setup пересоберёт образ при обновлении фреймворка.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      poppler-utils qpdf fonts-dejavu-core file zip unzip less \
  && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir numpy pandas matplotlib pypdf pdfplumber pillow reportlab \
      python-pptx openpyxl python-docx sympy pytest
RUN useradd -u 10000 -m -d /home/u sandbox
USER sandbox
WORKDIR /work
CMD ["sleep", "infinity"]

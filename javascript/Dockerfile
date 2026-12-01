FROM node:22-alpine

WORKDIR /app

ENV TZ=Asia/Ho_Chi_Minh \
    HOST=0.0.0.0 \
    PORT_BASE=8001 \
    SERVICE_NAME=planning

COPY javascript/package.json javascript/package-lock.json ./javascript/
RUN npm --prefix javascript ci --omit=dev

COPY javascript ./javascript
COPY giao_dien/admin.html giao_dien/user.html ./giao_dien/
COPY config.example.json ./config.example.json

EXPOSE 8003 8004

CMD ["sh", "-c", "node javascript/${SERVICE_NAME}/main.js"]

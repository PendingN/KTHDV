FROM node:22-alpine

WORKDIR /app/giao_dien

ENV TZ=Asia/Ho_Chi_Minh \
    HOST=0.0.0.0 \
    ADMIN_PORT=8090

COPY giao_dien/package.json giao_dien/main.js giao_dien/admin.html giao_dien/user.html ./

EXPOSE 8090

CMD ["node", "main.js"]

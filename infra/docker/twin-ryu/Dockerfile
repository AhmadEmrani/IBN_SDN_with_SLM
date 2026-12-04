FROM sdn-mininet-ryu-ryu-controller:latest

WORKDIR /app

COPY controller.py /app/
COPY digital_twin/runtime/twin_controller.py /app/

EXPOSE 6653 8080

CMD ["ryu-manager","--verbose","twin_controller.py","ryu.app.ofctl_rest"]

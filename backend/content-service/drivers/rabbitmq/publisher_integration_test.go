package rabbitmq

import (
	"context"
	"os"
	"os/exec"
	"testing"
	"time"

	"github.com/google/uuid"
	amqp "github.com/rabbitmq/amqp091-go"
)

// Run against a local broker:
//
//	RABBITMQ_TEST_URL=amqp://yetbota:yetbota@localhost:5672/ \
//	RABBITMQ_TEST_CONTAINER=yetbota-rabbit go test ./drivers/rabbitmq -run Integration -v
func TestIntegrationPublisherReconnectsAfterBrokerDrop(t *testing.T) {
	url := os.Getenv("RABBITMQ_TEST_URL")
	container := os.Getenv("RABBITMQ_TEST_CONTAINER")
	if url == "" || container == "" {
		t.Skip("set RABBITMQ_TEST_URL and RABBITMQ_TEST_CONTAINER to run")
	}
	ctx := context.Background()

	// Observe deliveries on a temporary queue bound to post.created.
	obs, err := amqp.Dial(url)
	if err != nil {
		t.Fatal(err)
	}
	defer obs.Close()
	och, _ := obs.Channel()
	_ = och.ExchangeDeclare(ExchangeEvents, "topic", true, false, false, false, nil)
	q, err := och.QueueDeclare("", false, true, true, false, nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := och.QueueBind(q.Name, RoutingPostCreated, ExchangeEvents, false, nil); err != nil {
		t.Fatal(err)
	}

	pub, err := NewPublisher(url)
	if err != nil {
		t.Fatal(err)
	}
	defer pub.Close()

	if err := pub.PublishPostCreated(ctx, uuid.New()); err != nil {
		t.Fatalf("first publish: %v", err)
	}

	// Simulate the broker dropping idle connections (kills the observer too).
	out, err := exec.Command("docker", "exec", container,
		"rabbitmqctl", "close_all_connections", "test drop").CombinedOutput()
	if err != nil {
		t.Fatalf("close_all_connections: %v %s", err, out)
	}
	time.Sleep(500 * time.Millisecond)

	if err := pub.PublishPostCreated(ctx, uuid.New()); err != nil {
		t.Fatalf("publish after drop should reconnect: %v", err)
	}

	// Re-observe: a fresh queue must receive a publish made on the reconnected channel.
	obs2, err := amqp.Dial(url)
	if err != nil {
		t.Fatal(err)
	}
	defer obs2.Close()
	och2, _ := obs2.Channel()
	q2, _ := och2.QueueDeclare("", false, true, true, false, nil)
	_ = och2.QueueBind(q2.Name, RoutingPostCreated, ExchangeEvents, false, nil)
	if err := pub.PublishPostCreated(ctx, uuid.New()); err != nil {
		t.Fatalf("third publish: %v", err)
	}
	msgs, _ := och2.Consume(q2.Name, "", true, true, false, false, nil)
	select {
	case <-msgs:
	case <-time.After(3 * time.Second):
		t.Fatal("message published after reconnect was not delivered")
	}
}

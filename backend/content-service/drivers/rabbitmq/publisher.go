package rabbitmq

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"sync"
	"time"

	"github.com/google/uuid"
	amqp "github.com/rabbitmq/amqp091-go"
)

const (
	ExchangeEvents = "yetbota.events"

	RoutingPostCreated     = "post.created"
	RoutingPostUpdated     = "post.updated"
	RoutingCommentCreated  = "comment.created"
	RoutingQuestionCreated = "question.created"
	RoutingQuestionUpdated = "question.updated"
	RoutingAnswerCreated   = "answer.created"
	RoutingAnswerUpdated   = "answer.updated"
)

type contentEvent struct {
	Event      string  `json:"event"`
	OccurredAt string  `json:"occurred_at"`
	PostID     *string `json:"post_id,omitempty"`
	CommentID  *string `json:"comment_id,omitempty"`
	QuestionID *string `json:"question_id,omitempty"`
	AnswerID   *string `json:"answer_id,omitempty"`
}

// Publisher sends content events with publisher confirms. It reconnects on
// demand: hosted brokers drop idle connections, and a startup outage must not
// disable publishing until the next restart.
type Publisher struct {
	url string

	mu   sync.Mutex
	conn *amqp.Connection
	ch   *amqp.Channel
}

const (
	confirmTimeout = 5 * time.Second
	dialTimeout    = 5 * time.Second
)

// NewPublisher returns a usable publisher even if the first connection
// attempt fails (the error is returned for logging); it retries on publish.
func NewPublisher(url string) (*Publisher, error) {
	if url == "" {
		return nil, fmt.Errorf("rabbitmq url is empty")
	}
	p := &Publisher{url: url}
	p.mu.Lock()
	defer p.mu.Unlock()
	return p, p.connectLocked()
}

func (p *Publisher) connectLocked() error {
	p.closeLocked()
	// Bounded dial: publishing runs inside API requests.
	conn, err := amqp.DialConfig(p.url, amqp.Config{
		Heartbeat: 10 * time.Second,
		Dial:      amqp.DefaultDial(dialTimeout),
	})
	if err != nil {
		return fmt.Errorf("dial rabbitmq: %w", err)
	}
	ch, err := conn.Channel()
	if err != nil {
		_ = conn.Close()
		return fmt.Errorf("open channel: %w", err)
	}
	if err := ch.ExchangeDeclare(ExchangeEvents, "topic", true, false, false, false, nil); err != nil {
		_ = ch.Close()
		_ = conn.Close()
		return fmt.Errorf("declare exchange: %w", err)
	}
	if err := ch.Confirm(false); err != nil {
		_ = ch.Close()
		_ = conn.Close()
		return fmt.Errorf("enable confirms: %w", err)
	}
	p.conn, p.ch = conn, ch
	return nil
}

func (p *Publisher) closeLocked() {
	if p.ch != nil {
		_ = p.ch.Close()
	}
	if p.conn != nil {
		_ = p.conn.Close()
	}
	p.ch, p.conn = nil, nil
}

func (p *Publisher) Close() error {
	if p == nil {
		return nil
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	p.closeLocked()
	return nil
}

func (p *Publisher) PublishPostCreated(ctx context.Context, postID uuid.UUID) error {
	id := postID.String()
	return p.publish(ctx, RoutingPostCreated, contentEvent{
		Event: RoutingPostCreated, PostID: &id,
	})
}

func (p *Publisher) PublishPostUpdated(ctx context.Context, postID uuid.UUID) error {
	id := postID.String()
	return p.publish(ctx, RoutingPostUpdated, contentEvent{
		Event: RoutingPostUpdated, PostID: &id,
	})
}

func (p *Publisher) PublishCommentCreated(ctx context.Context, commentID, postID uuid.UUID) error {
	cid, pid := commentID.String(), postID.String()
	return p.publish(ctx, RoutingCommentCreated, contentEvent{
		Event: RoutingCommentCreated, CommentID: &cid, PostID: &pid,
	})
}

func (p *Publisher) PublishQuestionCreated(ctx context.Context, questionID uuid.UUID, postID *uuid.UUID) error {
	qid := questionID.String()
	ev := contentEvent{Event: RoutingQuestionCreated, QuestionID: &qid}
	if postID != nil {
		pid := postID.String()
		ev.PostID = &pid
	}
	return p.publish(ctx, RoutingQuestionCreated, ev)
}

func (p *Publisher) PublishQuestionUpdated(ctx context.Context, questionID uuid.UUID, postID *uuid.UUID) error {
	qid := questionID.String()
	ev := contentEvent{Event: RoutingQuestionUpdated, QuestionID: &qid}
	if postID != nil {
		pid := postID.String()
		ev.PostID = &pid
	}
	return p.publish(ctx, RoutingQuestionUpdated, ev)
}

func (p *Publisher) PublishAnswerCreated(ctx context.Context, answerID, questionID uuid.UUID) error {
	aid, qid := answerID.String(), questionID.String()
	return p.publish(ctx, RoutingAnswerCreated, contentEvent{
		Event: RoutingAnswerCreated, AnswerID: &aid, QuestionID: &qid,
	})
}

func (p *Publisher) PublishAnswerUpdated(ctx context.Context, answerID, questionID uuid.UUID) error {
	aid, qid := answerID.String(), questionID.String()
	return p.publish(ctx, RoutingAnswerUpdated, contentEvent{
		Event: RoutingAnswerUpdated, AnswerID: &aid, QuestionID: &qid,
	})
}

func (p *Publisher) publish(ctx context.Context, routingKey string, ev contentEvent) error {
	if p == nil {
		// RABBITMQ_URL not configured: the event is dropped.
		slog.Warn("event_not_published_no_rabbitmq", "routing_key", routingKey, "event", ev)
		return nil
	}
	ev.OccurredAt = time.Now().UTC().Format(time.RFC3339Nano)
	body, err := json.Marshal(ev)
	if err != nil {
		return err
	}

	p.mu.Lock()
	defer p.mu.Unlock()

	// One reconnect-and-retry covers a connection the broker closed while idle.
	for attempt := 1; ; attempt++ {
		err = p.publishLocked(ctx, routingKey, body)
		if err == nil {
			slog.Info("event_published", "routing_key", routingKey, "body", string(body))
			return nil
		}
		if attempt >= 2 || ctx.Err() != nil {
			return err
		}
		slog.Warn("event_publish_retrying", "routing_key", routingKey, "err", err.Error())
		p.closeLocked()
	}
}

func (p *Publisher) publishLocked(ctx context.Context, routingKey string, body []byte) error {
	if p.ch == nil || p.ch.IsClosed() || p.conn == nil || p.conn.IsClosed() {
		if err := p.connectLocked(); err != nil {
			return err
		}
	}
	ctx, cancel := context.WithTimeout(ctx, confirmTimeout)
	defer cancel()
	conf, err := p.ch.PublishWithDeferredConfirmWithContext(ctx, ExchangeEvents, routingKey, false, false, amqp.Publishing{
		ContentType:  "application/json",
		DeliveryMode: amqp.Persistent,
		Timestamp:    time.Now().UTC(),
		Body:         body,
	})
	if err != nil {
		return fmt.Errorf("publish: %w", err)
	}
	ok, err := conf.WaitContext(ctx)
	if err != nil {
		return fmt.Errorf("await confirm: %w", err)
	}
	if !ok {
		return fmt.Errorf("broker rejected (nack) %s", routingKey)
	}
	return nil
}

// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import Multiselect, { type MultiselectProps } from '@cloudscape-design/components/multiselect';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import Textarea from '@cloudscape-design/components/textarea';
import React from 'react';

import type { TopicPreview, TopicWatch } from '@/api/types';
import { useSession } from '@/auth/session';
import ConfirmDelete from '@/components/ConfirmDelete';
import NodeLink from '@/components/NodeLink';
import { useNotify } from '@/components/Notifications';
import { useAsync } from '@/hooks/useAsync';
import { ago, plural, when } from '@/lib/format';

/** The API's limits (backend insights/topics.py). */
export const TOPIC_MAX = 500;
export const DEFAULT_THRESHOLD = 0.3;

export const TOPIC_TYPES: [string, string][] = [
  ['signal', 'Signals'],
  ['trend', 'Trends'],
  ['gap', 'Gaps'],
  ['content_idea', 'Content ideas'],
  ['insight', 'Insights'],
  ['fact', 'Facts'],
  ['opinion', 'Opinions'],
  ['event', 'Events'],
  ['adoption', 'Adoption'],
  ['sentiment', 'Sentiment'],
];

const OPTIONS: MultiselectProps.Option[] = TOPIC_TYPES.map(([value, label]) => ({ value, label }));

/** Why the threshold text cannot be used, or null when it can (empty means the default). */
export function thresholdError(text: string): string | null {
  if (!text.trim()) return null;
  const n = Number(text);
  return Number.isFinite(n) && n >= 0 && n <= 1 ? null : 'Enter a number from 0 to 1, such as 0.3.';
}

/** Why the topic text cannot be used, or null when it can. */
export function topicError(text: string): string | null {
  if (!text.trim()) return 'Describe the topic in a few words or a sentence.';
  return text.length > TOPIC_MAX ? `Keep the topic to ${TOPIC_MAX} characters.` : null;
}

// The API stores "every type" as the full list (code review 4ff7d95d #12).
const typeText = (types: string[]) =>
  types.length === 0 || TOPIC_TYPES.every(([v]) => types.includes(v))
    ? 'Every type'
    : types.map((t) => TOPIC_TYPES.find(([v]) => v === t)?.[1] ?? t).join(', ');

/** Topic watches: topics in words, matched by meaning against new records, with a preview before saving. */
/** ``onChange`` runs after a topic is added or removed, so the page's digest can show it (code review 4ff7d95d #13). */
export default function TopicWatches({ onChange }: { onChange?: () => void }) {
  const { api } = useSession();
  const { fail, notify } = useNotify();
  const list = useAsync(() => api.topics(), [api]);
  const [topic, setTopic] = React.useState('');
  const [threshold, setThreshold] = React.useState('');
  const [types, setTypes] = React.useState<readonly MultiselectProps.Option[]>([]);
  const [preview, setPreview] = React.useState<TopicPreview | null>(null);
  const [busy, setBusy] = React.useState<'' | 'preview' | 'save'>('');
  const [removing, setRemoving] = React.useState<TopicWatch | null>(null);
  const [tried, setTried] = React.useState(false);
  // A change to the form makes the preview stale, so it goes (code review 4ff7d95d #13), and a preview still on
  // its way when the form changes is dropped when it lands (code review a98dfa5b N6).
  const edits = React.useRef(0);
  const edit = (change: () => void) => {
    change();
    edits.current += 1;
    setPreview(null);
  };

  const body = () => ({
    topic: topic.trim(),
    ...(threshold.trim() ? { threshold: Number(threshold) } : {}),
    ...(types.length ? { types: types.map((o) => o.value as string) } : {}),
  });
  const invalid = topicError(topic) ?? thresholdError(threshold);
  const items = list.data?.items ?? [];
  const full = list.data ? items.length >= list.data.max : false;

  const run = async (what: 'preview' | 'save') => {
    setTried(true);
    if (invalid) return;
    setBusy(what);
    try {
      if (what === 'preview') {
        const asked = edits.current;
        const found = await api.simulateTopic(body());
        if (asked === edits.current) setPreview(found);
      } else {
        await api.createTopic(body());
        notify('success', `Watching "${topic.trim()}": new records close to it show in your digest.`);
        setTopic('');
        setThreshold('');
        setTypes([]);
        setPreview(null);
        setTried(false);
        list.reload();
        onChange?.();
      }
    } catch (err) {
      fail(err);
    } finally {
      setBusy('');
    }
  };

  return (
    <Container
      header={
        <Header
          variant="h2"
          counter={list.data ? `(${items.length}/${list.data.max})` : undefined}
          description="Describe a topic in words; new records close to it in meaning reach your digest. An AI judge drops weak matches before a digest is delivered."
        >
          Watched topics
        </Header>
      }
    >
      <SpaceBetween size="l">
        {list.error ? (
          <Box color="text-status-error">
            Your topics could not be loaded. <Button variant="inline-link" onClick={list.reload}>Try again</Button>
          </Box>
        ) : (
          <Table wrapLines
            variant="embedded"
            loading={!list.data}
            loadingText="Loading topics"
            items={items}
            empty={<Box color="text-status-inactive">You watch no topics yet.</Box>}
            columnDefinitions={[
              { id: 'topic', header: 'Topic', cell: (w) => w.topic },
              { id: 'threshold', header: 'Threshold', cell: (w) => w.threshold.toFixed(2) },
              { id: 'types', header: 'Types', cell: (w) => typeText(w.types) },
              { id: 'at', header: 'Added', cell: (w) => ago(w.at) },
              {
                id: 'remove',
                header: '',
                cell: (w) => (
                  <Button variant="inline-link" ariaLabel={`Stop watching ${w.topic}`} onClick={() => setRemoving(w)}>
                    Stop watching
                  </Button>
                ),
              },
            ]}
          />
        )}
        <SpaceBetween size="s">
          <FormField label="Topic" errorText={tried ? topicError(topic) : null} constraintText={`${topic.length}/${TOPIC_MAX}`}>
            <Textarea
              value={topic}
              onChange={(e) => edit(() => setTopic(e.detail.value))}
              placeholder="For example: port congestion in South-East Asia"
              rows={2}
            />
          </FormField>
          <FormField
            label="Threshold (optional)"
            description={`Lowest similarity, 0 to 1, a record needs; higher is stricter. Default ${DEFAULT_THRESHOLD}.`}
            errorText={tried ? thresholdError(threshold) : null}
          >
            <Input value={threshold} inputMode="decimal" onChange={(e) => edit(() => setThreshold(e.detail.value))} placeholder={String(DEFAULT_THRESHOLD)} />
          </FormField>
          <FormField label="Types (optional)" description="Leave empty to cover every type.">
            <Multiselect selectedOptions={types} options={OPTIONS} onChange={(e) => edit(() => setTypes(e.detail.selectedOptions))} placeholder="Every type" />
          </FormField>
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={() => void run('preview')} loading={busy === 'preview'} disabled={busy === 'save'}>
              Preview matches
            </Button>
            <Button
              variant="primary"
              onClick={() => void run('save')}
              loading={busy === 'save'}
              disabled={busy === 'preview' || full}
            >
              Watch topic
            </Button>
          </SpaceBetween>
          {full && <Box variant="small">You watch the most topics allowed; stop watching one to add another.</Box>}
        </SpaceBetween>
        {preview && (
          <SpaceBetween size="xs">
            <Box variant="h3">
              {plural(preview.count, 'match', 'matches')} for &quot;{preview.topic}&quot; since {when(preview.since)}
            </Box>
            <Box variant="small" color="text-body-secondary">
              {preview.note}
            </Box>
            {preview.items.length === 0 ? (
              <Box color="text-status-inactive">No records are that close yet; try fewer words or a lower threshold.</Box>
            ) : (
              <ul className="air-digest">
                {preview.items.map((r) => (
                  <li key={r.id}>
                    <NodeLink node={{ id: r.id, title: r.title, evidence_url: undefined }} showSource={false} />{' '}
                    <Box variant="small" display="inline">
                      similarity {r.similarity.toFixed(2)}, {ago(r.updated_at)}
                    </Box>
                    {r.summary && <Box variant="p">{r.summary}</Box>}
                  </li>
                ))}
              </ul>
            )}
          </SpaceBetween>
        )}
      </SpaceBetween>
      {removing && (
        <ConfirmDelete
          header="Stop watching this topic?"
          onDismiss={() => setRemoving(null)}
          onConfirm={async () => {
            try {
              await api.deleteTopic(removing.id);
              notify('success', `Stopped watching "${removing.topic}".`);
            } catch (err) {
              fail(err);
            }
            setRemoving(null);
            list.reload();
            onChange?.();
          }}
        >
          New records about &quot;{removing.topic}&quot; will no longer reach your digest.
        </ConfirmDelete>
      )}
    </Container>
  );
}

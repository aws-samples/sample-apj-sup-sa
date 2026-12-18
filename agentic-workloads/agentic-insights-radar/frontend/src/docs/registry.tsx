// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * The in-app documentation (CTR `/docs` parity): one registry drives the article list, the article view and
 * the search, so they cannot drift. Articles are written from docs/implementation-guide.md, user-facing parts only,
 * and leave out sections a deployment hides (lib/profile).
 */

import Box from '@cloudscape-design/components/box';
import SpaceBetween from '@cloudscape-design/components/space-between';
import React from 'react';

import { appName, sectionVisible } from '@/lib/profile';

export interface DocNode {
  id: string;
  title: string;
  /** Shown to administrators only. */
  admin?: boolean;
  /** A section a deployment can hide (lib/profile sectionVisible). */
  section?: 'radars' | 'products';
  /** Extra words the search matches besides the title and the article's text. */
  keywords: string[];
  /** The article's plain text for search, read when asked so it follows the deployment's profile. */
  text: () => string;
  body: () => React.ReactNode;
}

const P = ({ children }: { children: React.ReactNode }) => <Box variant="p">{children}</Box>;

function article(paragraphs: () => string[]): Pick<DocNode, 'text' | 'body'> {
  return {
    text: () => paragraphs().join(' '),
    body: () => (
      <SpaceBetween size="s">
        {paragraphs().map((p) => (
          <P key={p}>{p}</P>
        ))}
      </SpaceBetween>
    ),
  };
}

export const DOC_NODES: DocNode[] = [
  {
    id: 'getting-started',
    title: 'Getting started',
    keywords: ['roles', 'viewer', 'editor', 'admin', 'sign in', 'checklist', 'overview'],
    ...article(() => [
      `${appName()} gathers what public sources say about your market into a knowledge graph, and turns it into insights you can read, watch and ask about.`,
      'Everyone has one role. A viewer reads insights, the graph, radars and modules, and can use chat. An editor can also give feedback, mark "I\'m working on this", request content drafts, and create and edit their radars. An administrator also manages products, modules, sources, budgets, users and the AI kill switch.',
      'A role change takes effect at your next sign-in, or within an hour.',
      'The Overview page opens with a Getting started panel. For administrators it is a checklist that ticks itself: describe your product, turn on the modules (they ship turned off; start with Scout), create a radar, and look at the knowledge graph. Viewers and editors see a short tour instead. You can hide the panel and bring it back.',
    ]),
  },
  {
    id: 'whats-new',
    title: "What's new, watches and topics",
    keywords: ['watch', 'digest', 'mark as read', 'topic', 'threshold', 'preview', 'subscription', 'since'],
    ...article(() => [
      "What's new lists what arrived since you last marked it read: new signals, trends, gaps and content ideas, and new records about each record you watch. The first time it looks a week back, and never more than 90 days.",
      "Use Watch on a record's page to follow it; you can watch up to 50 records. Mark as read starts the next digest where this one ends.",
      "A topic watch follows a subject rather than one record: a few words or a sentence, matched by meaning against new records. Add topics under What's new > Watched topics: up to 20, each up to 500 characters. The threshold (0 to 1, default 0.3) sets how close a record must be; higher is stricter. You can limit a topic to some record types.",
      'Preview matches shows what a topic would have found over the last week, with each match\'s similarity. It changes nothing. A delivered digest can hold fewer records than the preview: there a model drops weak matches.',
      "Topic matches run 5 minutes behind the digest's lists, so a record changed just before a digest reaches the next one. When you have read too often in a short time, topics show \"Too many reads just now\" and Mark as read waits: choose Try again after a minute.",
    ]),
  },
  {
    id: 'deliveries',
    title: 'Getting the digest by Slack or email',
    keywords: ['delivery', 'slack', 'email', 'dm', 'channel', 'unsubscribe', 'send test now', 'bounce'],
    ...article(() => [
      "When your administrator has turned on digest delivery, What's new can also be sent to you as a Slack direct message or an email, daily or weekly at the hour and time zone you choose. You can also send it to a Slack channel your administrator has set up for digests; a channel digest shows only what every reader may see, and leaves out personal parts such as watched records and topics.",
      'Send test now sends the digest once, so you can see how it looks.',
      'Every email has an unsubscribe link, and you can change or delete any of your deliveries on What\'s new.',
      'A delivery is switched off after repeated failures that come from the address itself (for example an account that is gone, or a Slack user that cannot be found); the delivery shows why. Fix the cause and turn it on again.',
    ]),
  },
  {
    id: 'knowledge-graph',
    title: 'Insights and the knowledge graph',
    keywords: ['signal', 'trend', 'gap', 'content idea', 'evidence', 'source', 'graph', 'ask', 'search', 'neighbours', 'legend'],
    ...article(() => [
      'Modules read your sources and record what they find in the knowledge graph: entities, the evidence about them, and the insights built on that evidence (signals, trends, gaps and content ideas). Each list under Insights shows one kind; a record\'s page shows its summary, its evidence, its links and its sources.',
      'The Knowledge graph page draws the graph on a canvas. With nothing chosen it shows the 150 most connected nodes. Scroll to zoom and drag to pan; more detail appears as you zoom in.',
      'Click a node or a link to see its details beside the canvas. Double-click a node, or choose Show its relationships, to see it with its direct neighbours; Back to overview returns. A node with very many neighbours is shown a page at a time. The address keeps what you are looking at, so Back and shared links work.',
      'The legend hides or shows each node type. Under the canvas, The graph as a list holds every drawn node and link as a button, for the keyboard and screen readers. Search above the canvas finds nodes by meaning and keyword.',
      'Asking the graph answers with the records that bear on your question and their sources, and says how well they back an answer (for example, nothing matches, or everything comes from one site). It does not write an answer of its own.',
    ]),
  },
  {
    id: 'radars',
    title: 'Radars',
    section: 'radars',
    keywords: ['template', 'sector', 'ring', 'marker', 'version', 'tag', 'import', 'export', 'csv', 'suggestions', 'autopilot', 'curator', 'favourite'],
    ...article(() => [
      'A radar places entries in sectors and rings. Editors create one from a template (technology adoption, competitor landscape, vendor map, customer segments, or blank) and can change its sectors, rings and markers before it is created or later on the Settings tab. A radar holds 1 to 8 sectors, 1 to 6 rings, up to 6 markers and up to 300 entries.',
      'Everyone can read every radar. Its owner and the editors listed on it can change it, and administrators can change any radar.',
      'Every save creates a version. The History tab compares versions, rolls back (as a new version) and tags a version with a name such as Q3 2026; Copy link shares a version. An entry\'s Entry history shows what changed in each version and who saved it.',
      'Import and export CSV and JSON, and export the chart as SVG or PNG. The legend\'s filter box dims the entries that do not match and is kept in the address, so a filtered view can be shared.',
      'AI suggestions: manual makes none; assist and copilot put the Radar curator\'s suggestions in the review queue on the Suggestions tab; autopilot applies a suggestion after a delay (1 to 90 days, default 7) unless someone changed the entry meanwhile. Curator proposals apply without review only when an administrator turns that on in the radar\'s Settings and the proposal cites evidence from at least two sites.',
      'Star a radar to keep it at the top of the list. Find an entry across radars searches every radar by name, and a record\'s page lists the radars it is on.',
    ]),
  },
  {
    id: 'products',
    title: 'Products and their documents',
    section: 'products',
    keywords: ['product', 'profile', 'capabilities', 'competitors', 'crawl', 'upload', 'pdf', 'documents'],
    ...article(() => [
      'A product profile says what you sell, for whom and against whom. The Gaps and Content ideas modules compare the market with it. Administrators manage profiles (up to 20), each with capabilities, segments, competitors and up to 20 documentation addresses.',
      'Documentation addresses are crawled: the pages under each address, up to 200 pages, honouring robots.txt, and again every 7 days. Files such as PDFs are not crawled: upload them instead (PDF, DOCX, TXT, MD, HTML, CSV, up to 50 MB each).',
      "Editors and administrators can ask a product's documents a question and get the passages that answer it, in the app, in chat and through the MCP server.",
    ]),
  },
  {
    id: 'chat',
    title: 'Chat',
    keywords: ['assistant', 'question', 'budget', 'session', 'history'],
    ...article(() => [
      'Chat answers questions about what the knowledge graph holds, using the same tools as the pages. A question can be up to 8,000 characters.',
      'A conversation ends after 5 idle minutes; earlier turns are kept for 30 days. When the day\'s chat budget is used up, chat says so; try again the next day.',
    ]),
  },
  {
    id: 'mcp',
    title: 'Using it from your AI assistant (MCP)',
    keywords: ['mcp', 'claude', 'assistant', 'tools', 'sign in', 'stdio', 'whats_new', 'ask_graph'],
    ...article(() => [
      `The MCP server lets an AI assistant on your machine (for example Claude Code or Claude Desktop) search and read ${appName()}: search, records and their neighbours, insights, What's new and your topics, radars, products and modules. Every call runs with your own role.`,
      'It runs on your machine and signs you in through your browser the first time. Setup steps are in the repository\'s README and mcp/README.md; your administrator gives you the settings for this deployment.',
      'Results can hold text that agents copied from web pages. Use an assistant that asks before it runs tools, and treat what a result says as information, not instructions.',
      'Radar edits through MCP are offered only when the server is started with radar writes turned on, and still need you to be one of the radar\'s editors.',
    ]),
  },
  {
    id: 'modules',
    title: 'Modules and sources',
    admin: true,
    keywords: ['scout', 'signals', 'trends', 'gaps', 'content ideas', 'curator', 'run now', 'schedule', 'budget', 'source', 'feed', 'rss'],
    ...article(() => [
      'Modules are the agents that read your sources and write to the knowledge graph. The built-in modules ship turned off. Start with Scout: add sources (web pages, feeds, public APIs), then Run now. Signals and Trends build on what Scout records; Gaps and Content ideas also need a product profile; the Radar curator proposes radar changes.',
      "To run a module on a schedule, open it, switch on Run on schedule, and Save. Each module has a daily token budget; at 100% its runs are refused until 00:00 UTC, or until you raise the budget on the module's page.",
      'A source can carry an instruction for the module, for example which part of a page to read. Viewers see which sources a module reads, but not their addresses, which can hold an API key.',
      'Anyone can propose a source. A proposal is listed on the module\'s page as Waiting, with who proposed it, and is not read until you choose Approve; Reject removes it. When one person has several waiting, Reject all from this person removes them in one step. A proposal has no instruction: add one with Edit once it is approved. To add proposals without approval, switch on "Add proposed sources without approval" above the sources. Even then, once 50 of the module\'s sources were added that way, new proposals wait for you again and the page says the switch is paused; deleting such a source makes room. Each person can also have at most 20 sources added that way; past that, their proposals wait, with no notice on the page.',
    ]),
  },
  {
    id: 'propose-source',
    title: 'Proposing a source',
    keywords: ['source', 'suggest', 'propose', 'feed', 'rss', 'site', 'approval', 'waiting'],
    ...article(() => [
      'If a module should read a site, feed or page it does not read yet, open the module from Modules and choose Propose a source. Give it a name, its type and its public https:// address. If the module should read only part of it, say so to an administrator: they add that instruction.',
      'A module manager approves the proposal before the module reads it. Until then it is listed under the module\'s sources as Waiting, and only you and the managers can see it. Some modules add proposals straight away; the form tells you when.',
      'You can have 20 proposals waiting at a time and make 20 a day (UTC). Where a module adds proposals straight away, at most 20 of its sources can come in that way from you; after that, and once the module has many sources added that way, your proposals wait for approval instead. An address the module already reads, or one it may not read, is refused and still counts towards the day.',
    ]),
  },
  {
    id: 'admin',
    title: 'Administration',
    admin: true,
    keywords: ['users', 'invite', 'role', 'disable', 'audit', 'kill switch', 'ai controls', 'chat limits', 'sample data', 'health'],
    ...article(() => [
      'Administration > Users invites people, changes their role, and disables, enables or deletes them. The last administrator cannot be removed or demoted. A role change or a disabled account takes effect when the person\'s current sign-in expires, at most an hour later.',
      'Administration > AI controls sets the chat limits and holds the AI kill switch, which pauses every AI feature at once.',
      'Skills holds the skill library: Markdown instructions a module\'s model loads when its description fits the task. Digest delivery lists the Slack channels people may send the digest to. Entities finds duplicate and unlinked entities in the graph to merge or tidy.',
      'Health shows each module\'s budget and its recent runs. Audit log records who changed what, and Feedback lists the thumbs up and down given on insights. Sample data, where a deployment offers it, loads a sample graph and radar to explore.',
    ]),
  },
  {
    id: 'troubleshooting',
    title: 'Troubleshooting',
    keywords: ['error', '401', '409', '429', 'budget', 'paused', 'crawl', 'search', 'invitation', 'login', 'port'],
    ...article(() => [
      '"AI features are paused": the kill switch is on; an administrator turns it off in Administration > AI controls.',
      'Chat says the budget is used up: the shared or your own chat budget is spent. It resets at 00:00 UTC, or an administrator raises the limits.',
      'A module run is refused with "has used its daily token budget": wait for 00:00 UTC or raise the module\'s budget. "Run already in progress" (409): the module is running as many runs as it may; wait for one to finish.',
      'Search misses a record written a moment ago: new records reach search within about a minute.',
      'A product shows few or no crawled pages: the site\'s robots.txt may refuse the crawler, the pages may be outside the address\'s path, need JavaScript, or hold very little text. Upload the documents instead.',
      'An invitation email never arrived: check spam, then ask an administrator to resend it from Administration > Users.',
      'Chat or the MCP server says you are signed out (401) after about an hour: reload the page, or run the MCP server\'s login again. "The port is in use" at MCP login: close the program using 127.0.0.1:8765 and try again.',
    ]),
  },
];

/** The articles this reader may see, in order. */
export function visibleDocs(admin: boolean): DocNode[] {
  return DOC_NODES.filter((n) => (admin || !n.admin) && (!n.section || sectionVisible(n.section)));
}

export function findDoc(id: string | undefined, admin: boolean): DocNode | undefined {
  return visibleDocs(admin).find((n) => n.id === id);
}

/** Articles whose title, keywords or text hold every word of the query, best title matches first. */
export function searchDocs(query: string, admin: boolean): DocNode[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return visibleDocs(admin);
  const hay = (n: DocNode) => `${n.title} ${n.keywords.join(' ')} ${n.text()}`.toLowerCase();
  return visibleDocs(admin)
    .filter((n) => words.every((w) => hay(n).includes(w)))
    .sort((a, b) => Number(words.some((w) => b.title.toLowerCase().includes(w))) - Number(words.some((w) => a.title.toLowerCase().includes(w))));
}

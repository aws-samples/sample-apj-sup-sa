// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/** Documentation (CTR `/docs` parity): `/docs` and `/docs/:id`, an article list with search beside the article. */

import Box from '@cloudscape-design/components/box';
import Container from '@cloudscape-design/components/container';
import ContentLayout from '@cloudscape-design/components/content-layout';
import Grid from '@cloudscape-design/components/grid';
import Header from '@cloudscape-design/components/header';
import Link from '@cloudscape-design/components/link';
import SpaceBetween from '@cloudscape-design/components/space-between';
import TextFilter from '@cloudscape-design/components/text-filter';
import React from 'react';
import { useNavigate, useParams } from 'react-router-dom';

import { can, useSession } from '@/auth/session';
import { findDoc, searchDocs, visibleDocs } from '@/docs/registry';

export function DocsPage() {
  const { id } = useParams();
  const navigate = useNavigate();
  const { me } = useSession();
  const admin = can(me, 'user.manage');
  const [query, setQuery] = React.useState('');
  const all = visibleDocs(admin);
  const listed = searchDocs(query, admin);
  const doc = id ? findDoc(id, admin) : all[0];
  const go = (to: string) => (e: CustomEvent) => {
    e.preventDefault();
    navigate(to);
  };
  return (
    <ContentLayout header={<Header variant="h1" description="How to use this app, and what to do when something goes wrong.">Documentation</Header>}>
      <Grid gridDefinition={[{ colspan: { default: 12, s: 4 } }, { colspan: { default: 12, s: 8 } }]}>
        <Container header={<Header variant="h2">Articles</Header>}>
          <SpaceBetween size="s">
            <TextFilter
              filteringText={query}
              filteringPlaceholder="Search the documentation"
              filteringAriaLabel="Search the documentation"
              onChange={({ detail }) => setQuery(detail.filteringText)}
              countText={query ? `${listed.length} ${listed.length === 1 ? 'match' : 'matches'}` : undefined}
            />
            {listed.length === 0 ? (
              <Box color="text-status-inactive">No article matches. Try fewer words.</Box>
            ) : (
              <ul style={{ margin: 0, paddingLeft: '1.25rem', lineHeight: 1.9 }}>
                {listed.map((n) => (
                  <li key={n.id}>
                    {n.id === doc?.id ? (
                      <Box variant="strong">{n.title}</Box>
                    ) : (
                      <Link href={`/docs/${n.id}`} onFollow={go(`/docs/${n.id}`)}>
                        {n.title}
                      </Link>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </SpaceBetween>
        </Container>
        {doc ? (
          <Container header={<Header variant="h2">{doc.title}</Header>}>{doc.body()}</Container>
        ) : (
          <Container header={<Header variant="h2">No such article</Header>}>
            <Box variant="p">
              There is no article at this address, or it is not one you can see.{' '}
              <Link href="/docs" onFollow={go('/docs')}>
                Go to the documentation
              </Link>
              .
            </Box>
          </Container>
        )}
      </Grid>
    </ContentLayout>
  );
}

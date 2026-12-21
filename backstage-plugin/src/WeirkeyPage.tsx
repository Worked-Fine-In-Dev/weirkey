import { useApi } from "@backstage/frontend-plugin-api";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardFooter,
  CardHeader,
  Flex,
  Select,
  Text,
  TextField,
} from "@backstage/ui";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { type Actor, type System, type WeirkeyRequest, weirkeyApiRef } from "./api.ts";
import { canDecide, describeScope, policyReasons, statusLabel } from "./logic.ts";

interface Data {
  me: Actor;
  systems: System[];
  pending: WeirkeyRequest[];
  mine: WeirkeyRequest[];
}

export function WeirkeyPage() {
  const api = useApi(weirkeyApiRef);
  const [data, setData] = useState<Data>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState<string>();

  const load = useCallback(async () => {
    try {
      const [me, systems, pending, mine] = await Promise.all([
        api.me(),
        api.systems(),
        api.requests({ status: "pending_approval" }),
        api.requests({ mine: true }),
      ]);
      setData({ me, systems, pending: pending.filter((r) => canDecide(r, me)), mine });
      setError(undefined);
    } catch (err) {
      setError((err as Error).message);
    }
  }, [api]);

  useEffect(() => {
    void load();
  }, [load]);

  const act = useCallback(
    async (key: string, fn: () => Promise<unknown>): Promise<boolean> => {
      setBusy(key);
      try {
        await fn();
        await load();
        return true;
      } catch (err) {
        setError((err as Error).message);
        return false;
      } finally {
        setBusy(undefined);
      }
    },
    [load],
  );

  if (!data) {
    return error ? <Alert status="danger" title={error} /> : <Text>Loading…</Text>;
  }
  const systemName = (id: string | null) =>
    data.systems.find((s) => s.id === id)?.name ?? "no system";

  return (
    <Flex direction="column" gap="6" p="4">
      {error && <Alert status="danger" title={error} />}
      <AskForm
        systems={data.systems}
        busy={busy === "ask"}
        onSubmit={(input) => act("ask", () => api.request(input))}
      />
      <Section
        title="Waiting for your approval"
        empty="Nothing needs your approval."
        note="Approve or deny in Weirkey's web UI or in Slack."
      >
        {data.pending.map((req) => (
          <RequestCard key={req.id} req={req} system={systemName(req.system_id)} />
        ))}
      </Section>
      <Section
        title="Your requests"
        empty="You haven't asked for anything yet."
        note="Run or cancel a request in Weirkey's web UI or with the weirkey CLI."
      >
        {data.mine.map((req) => (
          <RequestCard key={req.id} req={req} system={systemName(req.system_id)} />
        ))}
      </Section>
    </Flex>
  );
}

function AskForm(props: {
  systems: System[];
  busy: boolean;
  onSubmit: (input: { text: string; systemId?: string; justification?: string }) => Promise<boolean>;
}) {
  const [text, setText] = useState("");
  const [systemId, setSystemId] = useState<string>();
  const [justification, setJustification] = useState("");
  return (
    <Card>
      <CardHeader>
        <Text as="h2" variant="title-small">
          Ask for access
        </Text>
      </CardHeader>
      <CardBody>
        <Flex direction="column" gap="3">
          <TextField
            label="What do you need?"
            placeholder="read the payments logs in production for 30 minutes"
            value={text}
            onChange={setText}
            isRequired
          />
          <Select
            label="System"
            options={props.systems.map((s) => ({ id: s.id, label: `${s.name} (${s.environment})` }))}
            value={systemId ?? null}
            onChange={(key) => setSystemId(key == null ? undefined : String(key))}
          />
          <TextField label="Why?" value={justification} onChange={setJustification} />
        </Flex>
      </CardBody>
      <CardFooter>
        <Button
          variant="primary"
          isDisabled={!text.trim()}
          isPending={props.busy}
          onPress={async () => {
            const sent = await props.onSubmit({
              text: text.trim(),
              systemId,
              justification: justification.trim() || undefined,
            });
            // Keep the draft if Weirkey refused it, so it can be fixed.
            if (sent) {
              setText("");
              setJustification("");
            }
          }}
        >
          Ask
        </Button>
      </CardFooter>
    </Card>
  );
}

function Section(props: { title: string; empty: string; note: string; children: ReactNode[] }) {
  return (
    <Flex direction="column" gap="3">
      <Text as="h2" variant="title-small">
        {props.title}
      </Text>
      {props.children.length ? (
        <>
          <Text color="secondary">{props.note}</Text>
          {props.children}
        </>
      ) : (
        <Text color="secondary">{props.empty}</Text>
      )}
    </Flex>
  );
}

function RequestCard(props: { req: WeirkeyRequest; system: string }) {
  const { req } = props;
  const reasons = policyReasons(req);
  return (
    <Card>
      <CardHeader>
        <Flex justify="between" align="center">
          <Text weight="bold">{req.raw_text ?? describeScope(req)}</Text>
          <Badge>{statusLabel(req.status)}</Badge>
        </Flex>
      </CardHeader>
      <CardBody>
        <Flex direction="column" gap="1">
          <Text>
            {describeScope(req)} on {props.system}
          </Text>
          {req.justification && <Text color="secondary">Why: {req.justification}</Text>}
          {reasons.length > 0 && <Text color="secondary">Policy: {reasons.join("; ")}</Text>}
        </Flex>
      </CardBody>
    </Card>
  );
}

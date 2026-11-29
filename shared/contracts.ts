import { z } from 'zod';

export const fruitSchema = z.enum(['apples', 'bananas', 'durians']);
export const querySchema = z.object({ fruit: z.union([fruitSchema, z.literal('all')]) }).strict();
export type InventoryQuery = z.infer<typeof querySchema>;
export const inventorySchema = z.object({
  company: z.literal('FrUIT DISTRUBITION'), unit: z.literal('individual fruits'), demo: z.literal(true),
  items: z.array(z.object({ fruit: fruitSchema, quantity: z.number().int().nonnegative() })).length(3)
    .refine(items => new Set(items.map(item => item.fruit)).size === 3, 'Each fruit must occur once'),
});
export type Inventory = Omit<z.infer<typeof inventorySchema>, 'items'> & {
  items: { fruit: z.infer<typeof fruitSchema>; quantity: number }[];
  checkedAt: string;
};
export const messageSchema = z.object({
  itemId: z.string().min(1).max(200), role: z.enum(['user', 'assistant']), text: z.string().max(20000),
  status: z.enum(['provisional', 'final', 'interrupted']), timestamp: z.string().datetime(),
  superseded: z.boolean().optional(), correctedFrom: z.string().max(200).optional(),
}).strict();
export type Message = z.infer<typeof messageSchema>;
const identitySchema = z.object({ userId: z.string(), role: z.enum(['driver', 'manager']) }).strict();
const eventBase = { identity: identitySchema.optional(), id: z.string().uuid(), at: z.string().datetime() };
export const sessionConfigSchema = z.object({
  model: z.string().min(1).max(200), prompt: z.string().max(50000),
  promptSha256: z.string().regex(/^[a-f0-9]{64}$/),
  tools: z.array(z.object({ name: z.string().max(200), description: z.string().max(4000), parameters: z.json() }).strict()).max(20),
}).strict();
export type SessionConfig = z.infer<typeof sessionConfigSchema>;
const toolIdentity = { callId: z.string().min(1).max(200), toolName: z.string().min(1).max(200), itemId: z.string().max(200).optional(), responseId: z.string().max(200).optional() };
export const transcriptEventSchema = z.discriminatedUnion('type', [
  z.object({ ...eventBase, type: z.literal('session_config'), config: sessionConfigSchema }).strict(),
  z.object({ ...eventBase, ...toolIdentity, type: z.literal('tool_call'), argumentsRaw: z.string().max(50000), arguments: z.json(), argumentsValidJson: z.boolean() }).strict(),
  z.object({ ...eventBase, ...toolIdentity, type: z.literal('tool_result'), status: z.enum(['success', 'error', 'cancelled']),
    outputRaw: z.string().max(50000).nullable(), result: z.json(), durationMs: z.number().finite().nonnegative(),
    delivery: z.enum(['submitted', 'not_submitted', 'unknown']), reason: z.string().max(300).optional(),
  }).strict(),
  z.object({ ...eventBase, type: z.literal('message'), message: messageSchema }).strict(),
  z.object({ ...eventBase, type: z.literal('correction'), originalItemId: z.string().max(200), originalText: z.string().max(20000), correctedText: z.string().min(1).max(4000), correctedItemId: z.string().max(200) }).strict(),
  z.object({ ...eventBase, type: z.literal('metric'), name: z.enum(['connection_ms', 'lookup_ms', 'response_start_ms', 'interruption', 'error']), value: z.number().finite().nonnegative(), detail: z.string().max(300).optional() }).strict(),
  z.object({ ...eventBase, type: z.literal('session'), state: z.enum(['started', 'connected', 'ended', 'failed']) }).strict(),
]);
export type TranscriptEvent = z.infer<typeof transcriptEventSchema>;
export type ToolEvent = Extract<TranscriptEvent, { type: 'tool_call' | 'tool_result' }>;
export type SessionInfo = { id: string };

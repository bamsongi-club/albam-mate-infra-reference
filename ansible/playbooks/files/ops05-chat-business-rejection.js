import { check } from 'k6';

import {
	clientMessageId,
	postMessage,
	setup as prepareFixture,
} from './lib/chat.js';

export const options = {
	setupTimeout: '2m',
	scenarios: {
		business_rejection: {
			executor: 'shared-iterations',
			vus: 1,
			iterations: 1,
			maxDuration: '1m',
		},
	},
	thresholds: {
		checks: ['rate==1'],
	},
};

export function setup() {
	return prepareFixture();
}

export default function (data) {
	const isolatedMissingRoom = { ...data.users[0], roomId: '9223372036854775807' };
	const response = postMessage(
		isolatedMissingRoom,
		clientMessageId(data.runId, 'business-rejection', 1, 1),
		'OPS-05 isolated business rejection',
	);
	check(response.response, {
		'chat rejects a missing isolated room as business input': (actual) => actual.status === 404,
	});
}

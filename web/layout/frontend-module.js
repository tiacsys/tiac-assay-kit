// SPDX-FileCopyrightText: 2026 TiaC Systems
// SPDX-License-Identifier: Apache-2.0

// Show the file explorer at the first start. Theia keeps the side panel closed by default.

import { FrontendApplicationContribution } from '@theia/core/lib/browser';
import { ContainerModule } from '@theia/core/shared/inversify';
import { FileNavigatorContribution } from '@theia/navigator/lib/browser/navigator-contribution';

export default new ContainerModule(bind => {
    bind(FrontendApplicationContribution).toDynamicValue(({ container }) => ({
        // Theia calls this only if the browser has no saved layout.
        initializeLayout: async () => {
            await container.get(FileNavigatorContribution).openView({ reveal: true });
        }
    })).inSingletonScope();
});

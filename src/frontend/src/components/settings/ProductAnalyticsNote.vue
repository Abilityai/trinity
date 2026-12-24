<template>
  <!-- Product analytics (trinity-enterprise#1872): read-only, shown only where the instance offers it.
       There is no switch here (operator ruling 7); DO_NOT_TRACK on the instance means it is never offered. -->
  <p v-if="analytics.offered" class="text-xs text-gray-600 dark:text-gray-300" data-testid="product-analytics-note">
    <template v-if="analytics.on">
      Product analytics is on: screens and actions go to PostHog in the EU; private content is hidden.
    </template>
    <template v-else>
      Product analytics is off on this instance just now.
    </template>
  </p>
</template>

<script setup>
import { useProductAnalyticsStore } from '../../stores/productAnalytics'

const analytics = useProductAnalyticsStore()
</script>

#  SPDX-License-Identifier: BSD-2-Clause
#
#  watch_dog.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2023 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require 'logger'
require_relative '../lib/github/plan_execution/finished'
require_relative '../lib/github/build/superseded_checks'

class WatchDog
  def perform
    @logger = Logger.new('watch_dog.log', 0, 1_024_000)
    @logger.info '>>> Running watchdog'

    suites = check_suites

    @logger.info ">>> Suites that need to be updated: #{suites.size}"

    check(suites)
    close_superseded_checks

    @logger.info '>>> Stopping watchdog'
  end

  private

  def check(suites)
    suites.each do |check_suite|
      @logger.info ">>> Updating suite: #{check_suite.inspect}"
      Github::PlanExecution::Finished.new({ 'bamboo_ref' => check_suite.bamboo_ci_ref }).finished
    rescue StandardError => e
      # One broken suite (e.g. a check run deleted at GitHub) must not stop the others
      @logger.error ">>> Suite #{check_suite.id} failed: #{e.class} #{e.message}"
    end
  end

  # Executions replaced by a newer commit whose check runs were left open at GitHub (see SupersededChecks).
  def close_superseded_checks
    closed = Github::Build::SupersededChecks.sweep
    @logger.info ">>> Superseded check runs closed: #{closed}"
  rescue StandardError => e
    @logger.error ">>> Superseded checks sweep failed: #{e.class} #{e.message}"
  end

  def check_suites
    CheckSuite.where(id: check_suites_fetch_map)
  end

  def check_suites_fetch_map
    CheckSuite
      .joins(:stages)
      .where(stages: { status: %w[queued in_progress] }, created_at: [..Time.now])
      .map(&:id)
      .uniq
  end
end

watch_dog = WatchDog.new
watch_dog.perform
